"""Password hashing that stays secure but doesn't swamp the server.

Password hashing is slow on purpose, and it is the only CPU-heavy thing this
site does. A class of 100 logging in or signing up in the same second is 100
hashes queued on a handful of cores, so the cost of one hash decides how long
the unluckiest student stares at the login button.

Measured on the 8-CPU machine this runs on (one hash, nothing else running):

    PBKDF2-SHA256, 1,000,000 rounds (stock Django)      ~640 ms
    scrypt N=2^14 r=8 p=5 (Django's scrypt default)     ~177 ms
    scrypt N=2^15 r=8 p=1                                ~84 ms
    scrypt N=2^14 r=8 p=1  <- used for new passwords     ~36 ms

With the Django default, 100 same-second logins waited 4.4 s (median) to 6.9 s.

What is used: scrypt at N=2^14, r=8, p=1, the "interactive login" parameters
from the scrypt paper. Each guess still needs 16 MB of memory and ~36 ms of a
core, which is what makes scrypt expensive to attack with GPUs.

The trade-off, plainly: p=1 is one fifth of the work of Django's default (p=5,
which is also the least OWASP recommends at this memory size). If somebody
stole the database, they could try passwords about five times faster than
before. That is still tens of guesses per second per core rather than the
billions a plain hash allows, and these are workshop quiz accounts, but a weak
password falls sooner. If that matters more than the login wait, set
`parallelism = 5` below (or delete the class attribute): nothing else changes.

Existing hashes keep working. A password stored with the old parameters, or
with PBKDF2, is checked with the parameters it was stored with and re-hashed
with the current ones the next time that user logs in.

Only a few hashes run at once in each worker process; the rest wait their
turn. hashlib releases the GIL while hashing, so without a limit a rush could
put a hash on every thread of every worker (8 x 16) on 8 cores, and requests
from students who are mid-quiz would share the cores with all of them. The
limit is PASSWORD_HASH_CONCURRENCY per process, default 2: with 8 workers that
is at most 16 hashes at once, enough to keep every core busy even when the
logins land unevenly across workers (throughput on this machine is flat from
8 hashes at once upwards), without the pile-up.

To go back to stock Django hashing, delete PASSWORD_HASHERS from settings.py.
"""
import os
import threading

from django.contrib.auth.hashers import PBKDF2PasswordHasher, ScryptPasswordHasher

_DEFAULT_LIMIT = 2
try:
    _LIMIT = max(1, int(os.environ.get("PASSWORD_HASH_CONCURRENCY") or _DEFAULT_LIMIT))
except ValueError:
    _LIMIT = _DEFAULT_LIMIT
_slots = threading.BoundedSemaphore(_LIMIT)


class QueuedScryptPasswordHasher(ScryptPasswordHasher):
    # Same algorithm name ("scrypt") as Django's hasher, so hashes stored with
    # the old p=5 still verify here (verify() uses the parameters in the hash)
    # and must_update() flags them for an upgrade at the next login.
    parallelism = 1

    def encode(self, password, salt, *args, **kwargs):
        with _slots:
            return super().encode(password, salt, *args, **kwargs)


class QueuedPBKDF2PasswordHasher(PBKDF2PasswordHasher):
    def encode(self, password, salt, *args, **kwargs):
        with _slots:
            return super().encode(password, salt, *args, **kwargs)
