"""Non-interactive child processes must never open a visible Windows console."""
from __future__ import annotations

import os
import subprocess


def hidden_process_kwargs(*, new_group: bool = False) -> dict:
    if os.name != "nt":
        return {"start_new_session": True} if new_group else {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if new_group:
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": flags, "startupinfo": info}
