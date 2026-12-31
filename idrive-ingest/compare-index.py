#!/usr/bin/env python3
"""Runs inside the backup VM after a run has ended: does IDrive hold every file on disk that was there when it began?

  python3 - CONTAINER SINCE LISTING < compare-index.py      prints one JSON line

The client keeps an index of what it looked at (cdp.ibenc_2.0, SQLite): ibfolder holds full folder names and ibfile the
names in each, both in single quotes; BACKUP_STATUS is 1 for a file IDrive holds. The run's own log goes before it: a
file the log names as failed and never as sent is not held, whatever the index says. Every path LISTING prints in the
container is looked up there. A file that is not held is `newer` when it was created or changed after SINCE, `gone` when
it is seen to have left the disk meanwhile, `sent` when the run's own log says it was sent (the index keeps 0 for nearly
every changed file it sends) or an earlier log does and the file has not changed since that run began, and `older`
otherwise: a file the run should have sent and did not. A listing
that reaches its own time limit (124) answers {"slow": true}. More than TOO_MANY `older` files answer {"many": true} with
the counts up to there and the folders that lack most. Folders it could not open (1, named on its stderr) are counted as `unlisted`: nobody knows what is in them. Every other fault is an error and no answer. The index is only read, and
nothing here writes to the backup set."""
import collections
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys

EXAMPLES = 50
TOO_MANY = 200_000      # files from before the run that are not held: that is no backup
AT_ONCE = 50_000        # files whose dates are asked for in one go
DATES_FOR_S = '1800'
SENT_LINE = re.compile(rb'\[SUCCESS\] \[[^\]]*\] \[(/.*)\] \[[^\[\]]*\]\s*$')
FAILED_LINE = re.compile(rb'\[FAILED\] \[(/.*?)\](?= Reason : |\s*$)')


class TooMany(Exception):
    pass


class CutOff(ValueError):
    pass


def state(path):
    """Size and time of the index and its write-ahead log: unchanged means nobody wrote to it."""
    return [(s.st_size, s.st_mtime_ns) if s else None for s in (os.stat(p) if os.path.exists(p) else None for p in (path, path + '-wal'))]


def index(path):
    """A function folder -> the names IDrive holds in it. The last few thousand folders are kept in memory."""
    # Without a write-ahead log beside it the file is complete, and opening it any other way would need to create one.
    whole = not os.path.exists(path + '-wal') or not os.path.getsize(path + '-wal')
    db = sqlite3.connect(f'file:{path}?' + ('immutable=1' if whole else 'mode=ro'), uri=True, timeout=60, isolation_level=None)
    db.text_factory = bytes
    db.execute('begin')                                     # one view of the index for the whole comparison
    db.execute('select DIRID from ibfolder limit 1').fetchone()
    kept = collections.OrderedDict()

    def names(folder):
        if folder in kept:
            kept.move_to_end(folder)
            return kept[folder]
        rows = db.execute('select f.NAME from ibfile f join ibfolder d on d.DIRID = f.DIRID '
                          'where d.NAME = cast(? as text) and f.BACKUP_STATUS = 1', (b"'" + folder + b"'",))
        kept[folder] = {bytes(name)[1:-1] for name, in rows}
        if len(kept) > 4000:
            kept.popitem(last=False)
        return kept[folder]
    return names


def paths(stream):
    """The NUL-separated paths of a stream."""
    rest = b''
    while block := stream.read(1 << 20):
        *full, rest = (rest + block).split(b'\0')
        yield from full
    if rest:
        raise CutOff('the listing was cut off')


def logs_of(folder):
    """The run logs, oldest first, with the time in the name of each."""
    return sorted((int(os.path.basename(log).split('_')[0]), log) for log in glob.glob(glob.escape(folder) + '/LOGS/[0-9]*_*'))


def sent_before(folder, since, dated):
    """Those of these files (path -> its last change) that a run before the one that began at `since` sent, by the last log
    that names them, and that have not changed since that run began. On 1 Jan 2027 a run had sent 1,209 files that the
    index had 0 for; the next run had no reason to send or to name them."""
    last = {}
    for began, log in logs_of(folder) if dated else ():
        if began >= since - 120:
            break
        with open(log, 'rb') as lines:
            named = [(hit.group(1), bool(sent)) for line in lines for sent in (SENT_LINE.search(line),)
                     if (hit := sent or FAILED_LINE.search(line)) and hit.group(1) in dated]
        last.update({path: None for path, ok in named if not ok})
        last.update({path: began - 120 for path, ok in named if ok})          # tried again and sent: sent, as in logged()
    return {path for path, began in last.items() if began is not None and dated[path] < began}


def logged(folder, since):
    """The files that the logs of runs that began at `since` or later list as sent, and those listed only as failed. A log
    is named EPOCH_STATUS_KIND; the client names it some seconds after its start. A name with a line break in it is in
    neither: the index alone speaks for it."""
    sent, failed = set(), set()
    for began, log in logs_of(folder):
        if began < since - 120:
            continue
        with open(log, 'rb') as lines:
            for line in lines:
                if hit := SENT_LINE.search(line):
                    sent.add(hit.group(1))
                elif hit := FAILED_LINE.search(line):
                    failed.add(hit.group(1))
    return sent, failed - sent


def compare(listing, held, changed, since, sent=frozenset(), failed=frozenset(), before=lambda dated: ()):
    files, missing, older = 0, [], {}           # older: path -> its last change, None when nobody could tell
    tally, newer = collections.Counter(), collections.Counter()
    place = lambda path: b'/'.join(path.split(b'/')[:-1][:7])

    def date():
        """Ask for the dates of the files in `missing` and sort them. The date comes before any verdict: in a run of two
        days other jobs can add more files than TOO_MANY, and those are no fault of the run."""
        when, left = changed(missing) if missing else ({}, set())
        for path in missing:
            kind = ('gone' if path in left else 'newer' if when.get(path, 0) >= since      # no date and not gone: unexplained
                    else 'sent' if path in sent else 'older')
            tally[kind] += 1
            if kind == 'newer':
                newer[place(path)] += 1
            if kind == 'older':
                older[path] = when.get(path)
        missing.clear()

    def found():
        folders = collections.Counter(p.rsplit(b'/', 1)[0] for p in older)
        most = lambda counts, n: [[os.fsdecode(folder), many] for folder, many in counts.most_common(n)]
        return {'files': files, 'held': files - sum(tally.values()), **{k: tally[k] for k in ('newer', 'gone', 'sent', 'older')},
                'older_files': [os.fsdecode(p) for p in sorted(older)[:EXAMPLES]], 'older_folders': most(folders, 20),
                'newer_places': most(newer, 20), 'older_places': most(collections.Counter(map(place, older)), 20)}

    for path in listing:
        files += 1
        folder, name = path.rsplit(b'/', 1)
        if path in failed or name not in held(folder + b'/'):
            missing.append(path)
            if len(missing) >= AT_ONCE:
                date()
                if tally['older'] > TOO_MANY:
                    raise TooMany(found())
    date()
    for path in before({path: at for path, at in older.items() if at is not None and path not in failed}):
        del older[path]
        tally.update(sent=1, older=-1)
    if tally['older'] > TOO_MANY:
        raise TooMany(found())
    return found()


def main(container, since, listing):
    base = subprocess.run(['docker', 'volume', 'inspect', 'idrive-config', '--format', '{{.Mountpoint}}'],
                          capture_output=True, text=True, check=True).stdout.strip()
    found = glob.glob(glob.escape(base) + '/user_profile/root/*@*/Backup/DefaultBackupSet/cdp.ibenc_2.0')
    if len(found) != 1:
        raise ValueError(f'{len(found)} indexes found')

    def ask(names, *command):
        """The NUL-separated answers of a command about these paths. Some may have left the disk (xargs then says 123)."""
        done = subprocess.run(['docker', 'exec', '-i', container, 'timeout', DATES_FOR_S, 'xargs', '-0', *command],
                              input=b'\0'.join(names) + b'\0', stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if done.returncode not in (0, 123):
            raise ValueError(f'asking about {len(names)} files ended with {done.returncode}')
        return done.stdout.split(b'\0')[:-1]

    def changed(missing):
        when = {name: int(at) for at, name in (row.split(b' ', 1) for row in ask(missing, 'stat', '--printf', r'%Z %n\0'))}
        left = [name for name in missing if name not in when]
        gone = ask(left, 'sh', '-c', r'for f; do [ -e "$f" ] || [ -L "$f" ] || printf "%s\0" "$f"; done', '_') if left else []
        return when, set(gone)

    before = state(found[0])
    with subprocess.Popen(['docker', 'exec', container, 'sh', '-c', listing], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as find:
        try:
            result = compare(paths(find.stdout), index(found[0]), changed, int(since), *logged(os.path.dirname(found[0]), int(since)),
                             lambda dated: sent_before(os.path.dirname(found[0]), int(since), dated))
            complaints = os.fsdecode(find.stderr.read()).strip().splitlines()
        except CutOff:
            result = None
        except BaseException as why:
            # Ending `docker exec` leaves its command alone: the listing would go on reading the drive.
            subprocess.run(['docker', 'exec', container, 'pkill', '-f', '^find /backup'], stderr=subprocess.DEVNULL)
            if not isinstance(why, TooMany):
                raise
            result = dict(why.args[0], many=True)
    if result and result.get('many'):
        pass
    elif find.returncode == 124:
        result = {'slow': True}
    elif result is None or find.returncode not in (0, 1) or find.returncode == 1 and not complaints:
        raise ValueError(f'the listing ended with {find.returncode}')
    elif state(found[0]) != before:
        raise ValueError('the index changed meanwhile')
    else:
        shut = complaints if find.returncode else []
        result.update(unlisted=int(shut[0]) if shut else 0, unlisted_folders=shut[1:])
    print(json.dumps(result))


if __name__ == '__main__':
    main(*sys.argv[1:])
