"""Read approved workspace material through pinned directory descriptors."""
import hashlib
import os
import pathlib
import stat
from contextlib import ExitStack

import group_config

MAX_DOC_BYTES = 8192
MAX_TOTAL_CHARS = 5500
MAX_DOCS = 32
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _directory(stack, path, parent=None):
    fd = os.open(path, DIR_FLAGS, dir_fd=parent)
    stack.callback(os.close, fd)
    return fd


def _read_approved_file(root_fd, name):
    rel = pathlib.Path(name)
    if not rel.parts or rel.is_absolute() or '..' in rel.parts:
        return ''
    with ExitStack() as stack:
        parent = root_fd
        for part in rel.parts[:-1]:
            parent = _directory(stack, part, parent)
        fd = os.open(rel.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return ''
        raw = os.read(fd, MAX_DOC_BYTES + 1)
    text = raw[:MAX_DOC_BYTES].decode('utf-8', errors='replace').strip()
    return text + ('\n…（已截断）' if len(raw) > MAX_DOC_BYTES else '')


def load_snapshot(workspace_path=None, approved_docs=None):
    raw = group_config.WORKSPACE if workspace_path is None else workspace_path
    docs = group_config.CONFIG.get('workspace_docs', []) if approved_docs is None else approved_docs
    if not isinstance(raw, str) or not isinstance(docs, list) or not 0 < len(docs) <= MAX_DOCS:
        return ''
    root = pathlib.Path(raw)
    if not root.is_absolute() or len(root.parts)<2 or '..' in root.parts:
        return ''
    snapshot = ''
    try:
        with ExitStack() as stack:
            parent = _directory(stack, root.anchor)
            for part in root.parts[1:]:
                parent = _directory(stack, part, parent)
            for name in docs:
                if not isinstance(name, str) or not name or len(name) > 512 or not name.isprintable():
                    continue
                try:
                    body = _read_approved_file(parent, name)
                except (OSError, ValueError):
                    continue
                if body:
                    snapshot += ('\n\n' if snapshot else '') + f'【已核准项目背景 · {name}】\n{body}'
                    if len(snapshot) >= MAX_TOTAL_CHARS:
                        return snapshot[:MAX_TOTAL_CHARS]
    except (OSError, ValueError):
        return ''
    return snapshot


def snapshot_digest(workspace_path=None, approved_docs=None, *, snapshot=None):
    if snapshot is None:
        snapshot = load_snapshot(workspace_path, approved_docs)
    return hashlib.sha256(snapshot.encode()).hexdigest()[:16] if snapshot else ''
