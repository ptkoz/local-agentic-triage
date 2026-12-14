"""Private log provisioning and pre-spawn rotation shared with the installer."""
from contextlib import ExitStack, contextmanager
import os
import stat

LOG_NAME = 'agentic-vulcan.log'
HISTORY = (LOG_NAME + '.1', LOG_NAME + '.2')
LOG_ROTATE_BYTES = 10 * 1024 * 1024


def _require(condition):
    if not condition:
        raise OSError('unsafe log object')


@contextmanager
def _directory(home, *, create=False):
    # Anchor traversal at HOME. O_NOFOLLOW protects only the last component.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(home, flags)
        stack.callback(os.close, directory)
        for name in ('Library', 'Logs', 'local-agentic-triage'):
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=directory)
                except FileExistsError:
                    pass
            directory = os.open(name, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        info = os.fstat(directory)
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                 and stat.S_IMODE(info.st_mode) == 0o700)
        yield directory


def _validate(info):
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
             and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)


def _history(directory):
    present = set()
    for name in HISTORY:
        try:
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        _validate(info)
        present.add(name)
    return present


def _open(directory, name):
    # A FIFO must not block the poller before fstat can reject it.
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(name, flags, 0o600, dir_fd=directory)
    try:
        info = os.fstat(descriptor)
        _validate(info)
        os.set_blocking(descriptor, True)
        return descriptor, info
    except BaseException:
        os.close(descriptor)
        raise


def provision_logs(home):
    with _directory(home, create=True) as directory:
        _history(directory)
        for name in (LOG_NAME, 'poll.log'):
            descriptor, _ = _open(directory, name)
            os.close(descriptor)


def open_vulcan_log(home):
    """Return one blocking append descriptor. Existing children keep their inodes."""
    with _directory(home) as directory:
        present = _history(directory)
        descriptor, current = _open(directory, LOG_NAME)
        if current.st_size <= LOG_ROTATE_BYTES:
            return descriptor
        try:
            named = os.stat(LOG_NAME, dir_fd=directory, follow_symlinks=False)
            _validate(named)
            _require(os.path.samestat(named, current))
            first, second = HISTORY
            if first in present:
                os.rename(first, second, src_dir_fd=directory, dst_dir_fd=directory)
            os.rename(LOG_NAME, first, src_dir_fd=directory, dst_dir_fd=directory)
            if first not in present and second in present:
                os.unlink(second, dir_fd=directory)
        finally:
            os.close(descriptor)
        descriptor, _ = _open(directory, LOG_NAME)
        return descriptor
