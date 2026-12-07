"""Public URL namespace for a knowledge base behind a shared gateway."""

import os
import re


def public_prefix() -> str:
    prefix = os.environ.get("KB_URL_PREFIX", "")
    if prefix and not re.fullmatch(r"(?:/[a-zA-Z0-9][a-zA-Z0-9_-]*)+", prefix):
        raise ValueError("KB_URL_PREFIX must be an absolute path without a trailing slash, for example /knowledge")
    return prefix
