"""In-memory activity shared by the tray and visible browser pages."""

import threading

# The server and tray have different event loops. Bursts need just one refresh.
changed = threading.Event()


def counts():
    from . import live_service, task_manager, watcher

    tasks = tuple(task_manager.TASKS.values())
    return {
        'running': sum(t.get('status') == 'running' for t in tasks),
        'queued': sum(t.get('status') == 'queued' for t in tasks),
        'scanning': len(watcher._SCANNING),
        'recording': live_service.active_count(),
    }
