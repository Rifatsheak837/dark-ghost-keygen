"""Identity and key helpers.

Everything here runs on the server. The browser never sees this module, so no
amount of inspecting the page lets a visitor regenerate or reverse a key.
"""

import secrets

# 32 unambiguous symbols (no 0/O/1/I). Keys are "DARK-" plus 13 of these.
KEY_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
KEY_BODY_LEN = 13


def new_key():
    """Return a fresh key.

    13 characters from a 32 symbol alphabet is ~65 bits of entropy drawn from
    the OS CSPRNG, so keys cannot be predicted, guessed or recomputed client
    side. The result always looks like ``DARK-G5N6GSBJCTHGQ``.
    """
    body = "".join(secrets.choice(KEY_ALPHABET) for _ in range(KEY_BODY_LEN))
    return "DARK-" + body


def client_ip(request):
    """Return the visitor's public IP.

    On Render the edge is Cloudflare: ``CF-Connecting-IP`` is written by
    Cloudflare, and Cloudflare rejects any request where the client supplies it
    (error 1000), so the value cannot be spoofed. ``X-Forwarded-For`` is
    appended to by the edge but keeps a client supplied value, so it is only a
    last resort for local runs.
    """
    for header in ("CF-Connecting-IP", "True-Client-IP"):
        value = request.headers.get(header)
        if value:
            return value.split(",")[0].strip()
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return (request.remote_addr or "0.0.0.0").strip()
