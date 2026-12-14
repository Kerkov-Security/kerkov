"""One TLS context for Kerkov's own HTTPS requests.

A client built without one loads the CA bundle itself, which takes a quarter of
a second on Windows. On the event loop, that freezes the whole interface before
every request.
"""

from __future__ import annotations

import asyncio
import ssl
from typing import Optional

import httpx

_context: Optional[ssl.SSLContext] = None


async def shared_tls_context() -> ssl.SSLContext:
    """The default verifying context, loaded off the event loop on first use."""
    global _context
    if _context is None:
        # Two first requests may both load it; either result serves.
        _context = await asyncio.to_thread(httpx.create_ssl_context)
    return _context
