"""Check or remove Python cache directories in a package staging tree."""

import argparse
import os
from pathlib import Path
import shutil
import stat
import sys


def cache_directories(root):
    """Scan fully before removal, without traversing links or junctions."""
    root_stat = root.lstat()
    if (not stat.S_ISDIR(root_stat.st_mode) or stat.S_ISLNK(root_stat.st_mode)
            or getattr(root_stat, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError(f'Root must be a real directory: {root}')

    caches = [root] if root.name == '__pycache__' else []
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                entry_stat = entry.stat(follow_symlinks=False)
                if (stat.S_ISLNK(entry_stat.st_mode)
                        or getattr(entry_stat, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    continue
                if stat.S_ISDIR(entry_stat.st_mode):
                    path = Path(entry.path)
                    if entry.name == '__pycache__':
                        caches.append(path)
                    pending.append(path)
    return caches


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remove', action='store_true', help='remove cache directories from staging')
    parser.add_argument('root', type=Path, metavar='ROOT')
    args = parser.parse_args(argv)
    try:
        caches = cache_directories(args.root)
        if args.remove:
            for path in sorted(caches, key=lambda item: len(item.parts), reverse=True):
                shutil.rmtree(path)
        else:
            for path in caches:
                print(path, file=sys.stderr)
            return int(bool(caches))
    except OSError as error:
        print(f'{args.root}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
