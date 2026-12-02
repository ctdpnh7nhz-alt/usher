"""Usher: a Home Screen web app for the media server."""

import os

# The image gets its version when it is built (the Dockerfile's USHER_BUILD_VERSION); nothing in the repository
# carries it, so a run from a checkout says "0.0.0".
__version__ = os.environ.get("USHER_BUILD_VERSION") or "0.0.0"
