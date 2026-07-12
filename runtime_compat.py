from __future__ import annotations

import asyncio
import sys
from typing import Any


def install_asyncio_exception_filter() -> None:
    """
    Suppress the harmless Windows Proactor disconnect traceback.

    WinError 10054 means a browser/client forcibly closed its socket. NiceGUI
    continues running; only this known connection-lost callback is ignored.
    Every other asyncio exception still goes to the default handler.
    """
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()

    def handler(
        active_loop: asyncio.AbstractEventLoop,
        context: dict[str, Any],
    ) -> None:
        exception = context.get("exception")
        handle = str(context.get("handle", ""))
        is_windows_reset = (
            sys.platform == "win32"
            and isinstance(exception, ConnectionResetError)
            and getattr(exception, "winerror", None) == 10054
            and "_call_connection_lost" in handle
        )
        if is_windows_reset:
            return
        if previous is not None:
            previous(active_loop, context)
        else:
            active_loop.default_exception_handler(context)

    loop.set_exception_handler(handler)
