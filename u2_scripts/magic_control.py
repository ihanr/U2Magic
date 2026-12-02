"""Local command/heartbeat bridge for the two groups in one magic engine."""
import json
import os
import tempfile
import threading
import time
from pathlib import Path


MODES = ('regular', 'map')


def read_json(path):
    for attempt in range(10):
        try:
            value = json.loads(Path(path).read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else {}
        except PermissionError:
            if attempt == 9:
                return {}
            threading.Event().wait(0.01)
        except (OSError, ValueError, TypeError):
            return {}


def write_json(path, data):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.magic-control-', delete=False) as handle:
            temporary = handle.name
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(10):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                # Windows readers briefly deny replacement while their handle is open.
                threading.Event().wait(0.01)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def run_controlled(factory, command_path, status_path, session, load_group_config=None):
    """Initialize only requested groups; keep heartbeats independent of their I/O."""
    lock = threading.Lock()
    groups = {mode: dict(state='stopped', requested=False, revision=0, config_revision=None, error='',
                        accepted=False, attempted=-1, thread=None, stop=None, initialized=False)
              for mode in MODES}
    shutdown = False
    tick = threading.Event()

    def supervise(mode, group, config_revision):
        stop = group['stop']

        def fail(exc):
            with lock:
                group['error'] = type(exc).__name__
            stop.set()

        def work(call):
            try:
                if not stop.is_set():
                    call()
                    if not stop.is_set():
                        raise RuntimeError('Worker exited before being stopped')
            except BaseException as exc:
                fail(exc)

        workers = []
        try:
            if load_group_config is None:
                calls = list(factory(mode, stop))
            else:
                if not isinstance(config_revision, str) or not config_revision:
                    raise ValueError('Missing group configuration revision')
                settings = load_group_config(mode, config_revision)
                if stop.is_set():
                    return
                calls = list(factory(mode, stop, settings))
            if not calls or any(not callable(call) for call in calls):
                raise ValueError('No workers configured')
            if stop.is_set():
                return
            for call in calls:
                thread = threading.Thread(target=work, args=(call,), daemon=True)
                thread.start()
                workers.append(thread)
            with lock:
                group['initialized'] = True
                if load_group_config is not None:
                    group['config_revision'] = config_revision
        except BaseException as exc:
            fail(exc)
        finally:
            for thread in workers:
                thread.join()

    while True:
        command = read_json(command_path)
        config_revisions = command.get('config_revisions')
        if not isinstance(config_revisions, dict):
            config_revisions = {}
        valid = (command.get('session') == session
                 and type(command.get('shutdown')) is bool
                 and isinstance(command.get('requested'), dict)
                 and isinstance(command.get('revisions'), dict))
        if valid:
            for mode, group in groups.items():
                requested = command['requested'].get(mode)
                revision = command['revisions'].get(mode)
                if (type(requested) is not bool or type(revision) is not int or revision < 0
                        or (not command['shutdown'] and (revision < group['revision']
                            or (revision == group['revision'] and requested != group['accepted'])))):
                    valid = False
                    break
        with lock:
            if valid:
                shutdown = shutdown or command['shutdown']
            for mode, group in groups.items():
                if valid:
                    group['revision'] = max(group['revision'], command['revisions'][mode])
                    group['accepted'] = command['requested'][mode]
                    group['requested'] = command['requested'][mode] and not shutdown
                else:
                    group['requested'] = False
                    # A rejected command must not resurrect work when the same file returns.
                    group['attempted'] = max(group['attempted'], group['revision'])
                thread, stop = group['thread'], group['stop']
                alive = thread is not None and thread.is_alive()
                if alive:
                    if not group['requested']:
                        stop.set()
                    elif not stop.is_set():
                        group['attempted'] = group['revision']
                    group['state'] = ('stopping' if stop.is_set() else
                                      'running' if group['initialized'] else 'starting')
                else:
                    if not group['requested'] and (shutdown or group['revision'] > group['attempted']):
                        group['error'] = ''
                    group['state'] = 'error' if group['error'] else 'stopped'
                    if group['requested'] and group['revision'] > group['attempted']:
                        group.update(attempted=group['revision'], error='', initialized=False,
                                     state='starting', stop=threading.Event())
                        group['thread'] = threading.Thread(target=supervise,
                            args=(mode, group, config_revisions.get(mode)), daemon=True)
                        group['thread'].start()
            status = dict(session=session, pid=os.getpid(), parent_pid=os.getppid(), updated_at=time.time(), modes={
                mode: {key: group[key] for key in ('state', 'requested', 'revision', 'config_revision', 'error')}
                for mode, group in groups.items()})
            done = shutdown and all(not group['thread'] or not group['thread'].is_alive()
                                    for group in groups.values())
        try:
            write_json(status_path, status)
        except OSError:
            # Losing the reporting channel must not leave an invisible spender running.
            shutdown = True
        if done:
            return
        tick.wait(0.1)
