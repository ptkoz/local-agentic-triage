"""Hand raw eduVULCAN mail to the local agentic-vulcan orchestrator."""
import logging
import os
import tempfile
from pathlib import Path

from local_agentic_triage.common.private_log import open_vulcan_log

VULCAN_SENDER = 'noreply@vulcan.net.pl'
log = logging.getLogger('local_agentic_triage')


def delegate_to_vulcan_handler(uid, raw, config):
    """Best effort: log a fixed result and never raise."""
    spawned = False
    try:
        home = Path.home()
        app = home / 'Library/Application Support/agentic-vulcan'
        with tempfile.TemporaryFile() as input_file:
            input_file.write(raw)
            input_file.seek(0)
            launcher = str(home / '.local/bin/agentic-vulcan-orchestrator')
            argv = [launcher, '--config', str(app / 'config.json')]
            output = open_vulcan_log(home)
            try:
                actions = [
                    (os.POSIX_SPAWN_DUP2, input_file.fileno(), 0),
                    (os.POSIX_SPAWN_DUP2, output, 1),
                    (os.POSIX_SPAWN_DUP2, output, 2),
                ]
                os.posix_spawn(launcher, argv, os.environ.copy(), file_actions=actions, setsid=True)
                spawned = True
            finally:
                os.close(output)
    except Exception:
        pass
    if spawned:
        log.info('agentic_vulcan_started uid=%s result=started', uid)
        return
    log.error('agentic_vulcan_failed uid=%s result=failed', uid)
