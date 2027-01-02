#!/usr/bin/env python3
"""Runs inside the backup VM after a run has ended: does IDrive's server hold what the client says it has sent?

  python3 - CONTAINER '{"since": S, "untils": [U, ...], "folders": [F, ...], "refused": [P, ...],
                                "places": {"/backup/NAME": "/its/folder/here", ...},
                                "turns": {SCOPE: [[["/backup/NAME", "/its/folder/here"], ...], FILES, MARK, DONE], ...}}' < server-shows.py

The client writes SUCCESS in its log and "held" in its index as soon as the upload was taken, so both can say that all is
well when it is not. The server itself is asked, in three ways:
  about files     of those the logs list as sent after SINCE and up to UNTIL, a few spread evenly over them, the last among
                  them, and the largest; the same between each UNTIL and the next, so that a small run has its own. The server says the size of the file it stores and when it first stored it, or that it has none. The
                  size must be that in the log, and a file sent as new must have come during that run, or be the file that is
                  on the drive now, byte count and time: a name that was there before keeps its first date. This is right
                  within seconds of an upload. A SUCCESS line proves nothing: on 2 Dec 2026 it stood for a video of
                  448 MB of which the server has the name and 0 bytes.
  about FOLDERs   how many files it lists below each, and their bytes. Exact, one quick question for a folder of any size,
                  but the list can be hours behind: on 1 Jan 2027 it lacked 790,000 files that the server gave back when
                  asked by path. Beside it what the client's index says of the folder, which it knows until the next scope starts;
                  without the REFUSED, files that IDrive does not take and that are in the index all the same.
                  It also keeps what has gone from the drive since an earlier run: on 2 Jan 2027 a folder of 11.6 GB had 29.9 GB there.
  about TURNS     finished scopes that the list does not show as they are on the drive, hours behind or with files of an
                  earlier run: does the server have all that is there now? A folder of which it lists just the files and bytes
                  on the drive is done; any other is opened: its own files by the names in its list, those not there as they
                  are on the drive by path, and then its subfolders in the same way. TURN_S seconds for all scopes, one after the
                  other; the next question goes on behind the DONE files, as long as the scope has the MARK it had then:
                  names, sizes and times. Not asked when it no longer has as many FILES as the run had. The bytes of the run
                  are no measure: the client's index has some files with 0 bytes, 400 KB of a folder of 24,164 files.

Read-only: the client's own program asks with its own login, and neither is printed. The answer, one JSON line:
  windows     for each UNTIL:
      sent        files the logs list as sent in that time
      asked, shown, unanswered       of the sample; no answer is never read as "not there"
      absent      up to 5 files that the server does not have as they were sent
  listed      {FOLDER: [files, bytes]}, None without an answer
  indexed     {FOLDER: [files, bytes]}
  again       {FOLDER: how many of its files were ever sent twice}: of these the server may have the older one, which neither
              the files nor the bytes of LISTED show when the size is the same
  turns       {SCOPE: {"mark": M, "done": how many of its files the server has, in order, "of": [files, bytes], "lacks": the
              file that ended it or None}}, None for one that is not what the run had, {"slow": true} for one whose drive
              took more than READ_S to read; none for which there was no time"""
import bisect
import calendar
import concurrent.futures
import glob
import hashlib
import heapq
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

SAMPLE = 12             # of each kind
AT_ONCE = 3             # questions at a time: the server answers slowly while a run starts
TURNS_AT_ONCE = 8       # the same for a finished scope
TURN_S = 600            # for finished scopes in one question: the backup's own loop waits for the answer
READ_S, LEAST_S = 600, 180      # to read one of them on its drive (2 Jan 2027: 25 minutes for 3,487 files, on a slow drive that another
                                # job wrote to), and what it then has at least for its questions
FEW = 3                 # files of a folder whose count says no more than its list
ANSWER_S = 60
CLIENT = '/opt/IDriveForLinux/idriveIt'
SLACK_S = 120           # the client names a log some seconds after the start, and its clock is not the server's
UNITS = {'bytes': 1, 'KB': 1 << 10, 'MB': 1 << 20, 'GB': 1 << 30, 'TB': 1 << 40}
SENT = re.compile(rb'^\[([^\]]+)\] \[SUCCESS\] \[\s*(\w+)\s*\] \[(/.*)\] \[([\d.]+ \w+)\]\s*$')
NONE = re.compile(r'^ERROR .*Reason: No such file or directory', re.M)


def logs_since(folder, since):
    """(time in the name, path) of the logs written to since then, oldest first."""
    return sorted((int(os.path.basename(log).split('_')[0]), log) for log in glob.glob(glob.escape(folder) + '/LOGS/[0-9]*_*')
                  if os.stat(log).st_mtime >= since)


def sent_files(logs, since):
    """(path, (sent at, start of the run if sent as a new file, size as the log writes it)) of every file these logs list as
    sent since then. The log writes UTC, for some files minutes late."""
    at = {}
    for began, log in logs:
        with open(log, 'rb') as lines:
            for line in lines:
                if hit := SENT.match(line):
                    when = at.get(hit[1])
                    if when is None:
                        when = at[hit[1]] = calendar.timegm(time.strptime(hit[1].decode(), '%a %b %d %H:%M:%S %Y'))
                    if when > since:
                        yield hit[3], (when, began if hit[2] == b'FULL' else None, hit[4].decode())


def size_of(written):
    number, unit = written.split()
    return float(number) * UNITS[unit]


def pick(files, untils, many):
    """For each stretch of time that ends at one of `untils`: how many files were sent, and `many` of them spread evenly,
    the last among them, and as many of the largest. With {path: how} for all of these: a file that was sent again, also later, is known by the last
    time. `files` is called twice: a log can list a million, and they are not kept."""
    counts, large = [0] * (len(untils) + 1), [[] for _ in range(len(untils) + 1)]
    for path, how in files():
        n = bisect.bisect_left(untils, how[0])
        counts[n] += 1
        (heapq.heappush if len(large[n]) < many else heapq.heappushpop)(large[n], (size_of(how[2]), path))
    large = [{path for _size, path in heap} for heap in large[:-1]] + [set()]
    wanted = [{round(i * (count - 1) / max(1, many - 1)) for i in range(many)} if count else set() for count in counts[:-1]] + [set()]
    chosen, samples, at = {}, [[] for _ in counts], [0] * len(counts)
    for path, how in files():
        n = bisect.bisect_left(untils, how[0])
        if (at[n] in wanted[n] or path in large[n]) and path not in samples[n]:
            samples[n].append(path)
        if path in chosen or path in samples[n]:
            chosen[path] = how
        at[n] += 1
    return counts[:-1], samples[:-1], chosen


def same(said, bytes_, when):
    """Does the server have this file, to the byte and the second?"""
    size, changed = re.search(r'<item size="(\d+) bytes"', said), re.search(r'<item mod_time="([^"]+)"', said)
    return bool(size and changed) and (bytes_, when) == (
        int(size[1]), calendar.timegm(time.strptime(changed[1], '%Y/%m/%d %H:%M:%S')))


def same_here(said, path, places):
    """Is what the server has the file that is on its drive now? A video of which the server had the name and 0 bytes was
    sent again on 1 Jan 2027; it came whole and kept the date of the first try."""
    for name, folder in places.items():
        if path.startswith(os.fsencode(name) + b'/'):
            try:
                here = os.stat(os.fsencode(folder) + path[len(os.fsencode(name)):])
                return same(said, here.st_size, int(here.st_mtime))
            except OSError:
                return False
    return False


def stored(said, how, path=b'', places={}):
    """Does the server have the file as it was sent? None when it is no answer."""
    size, first = re.search(r'<item size="(\d+) bytes"', said), re.search(r'<item create_time="([^"]+)"', said)
    if not size or not first:
        return False if NONE.search(said) else None
    _when, began, written = how
    number, unit = written.split()
    return (abs(int(size[1]) / UNITS[unit] - float(number)) < 0.0051                     # the log writes two decimals
            and (began is None or calendar.timegm(time.strptime(first[1], '%Y/%m/%d %H:%M:%S')) >= began - SLACK_S
                 or same_here(said, path, places)))


def on_drive(sources, refused=(), late=lambda: False):
    """The plain files of a scope, [(path as the client names it, size, second of change)], a folder's own before those of its
    subfolders, and {folder: (the first of its files in that list, the end of its own, the end of them all, their bytes, its
    subfolders)}. None when a part of it cannot be read; TimeoutError when it gets late."""
    files, folders, refused = [], {}, {os.fsencode(p) for p in refused}
    def take(name, here):
        first, size, found = len(files), 0, []
        with os.scandir(here) as entries:
            for e in entries:
                if late():
                    raise TimeoutError
                found.append((e.name, e.is_dir(follow_symlinks=False), e.stat(follow_symlinks=False) if e.is_file(follow_symlinks=False) else None))
        entries = sorted(found)
        for file, _is_folder, at in entries:
            if at and name + b'/' + file not in refused:
                files.append((name + b'/' + file, at.st_size, int(at.st_mtime)))
                size += at.st_size
        own, below = len(files), [(name + b'/' + sub, here + b'/' + sub) for sub, is_folder, _at in entries if is_folder]
        del entries, found
        size += sum(take(*sub) for sub in below)
        folders[name] = (first, own, len(files), size, [sub for sub, _here in below if folders[sub][2] > folders[sub][0]])
        return size
    try:
        for name, here in sources:
            take(os.fsencode(name.rstrip('/')), os.fsencode(here.rstrip('/')))
    except TimeoutError:
        raise
    except OSError:
        return None
    return files, folders


def names_in(said):
    """{name: (size, second of change, is it in the server's bin)} of the files a folder's list shows; None when the answer
    is not complete or has a row that is not understood: that could be the one which says that a file is in the bin."""
    if 'receiving file list' not in said or not re.search(r'^sent \d+ bytes  received', said, re.M):
        return None
    found, items = {}, re.findall(r'<item restype="F"((?: \w+="[^"]*")*) ?/?>', said)
    if len(items) != said.count('<item restype="F"'):
        return None
    for item in items:
        has = dict(re.findall(r' (\w+)="([^"]*)"', item))
        try:
            found[os.fsencode(html.unescape(has['fname']))] = (
                int(has['size']), calendar.timegm(time.strptime(has['mod_time'], '%Y/%m/%d %H:%M:%S')), has['in_trash'] != '0')
        except (KeyError, ValueError):
            return None
    return found


def sent_again(logs, folders):
    """The files below these folders that the client sent more than once or as a change, sorted. The server could still have
    an older version of them, and a folder's totals do not show that when the size is the same."""
    below, once, again = tuple(os.fsencode(folder.rstrip('/')) + b'/' for folder in folders), set(), set()
    for _began, log in logs if below else ():
        with open(log, 'rb') as lines:
            for line in lines:
                if (hit := SENT.match(line)) and hit[3].startswith(below):
                    if hit[2] != b'FULL' or hash(hit[3]) in once:
                        again.add(hit[3])
                    once.add(hash(hit[3]))
    return sorted(again)


def among(paths, folder):
    """How many of these sorted paths are below this folder."""
    return bisect.bisect_left(paths, folder + b'0') - bisect.bisect_left(paths, folder + b'/')


def in_turns(sources, count, mark, done, ask, names, until, refused=(), clock=time.monotonic, again=()):
    """One scope of TURNS, see above. `done` counts only files that the server was seen to have. AGAIN: see sent_again."""
    last = clock() + READ_S
    try:
        found = on_drive(sources, refused, lambda: clock() > last)
    except TimeoutError:
        return {'slow': True}
    if found is None:
        return None
    files, folders = found
    roots = [os.fsencode(name.rstrip('/')) for name, _here in sources]
    total = sum(folders[root][3] for root in roots)
    if len(files) != count:
        return None
    now = hashlib.sha256()
    for path, bytes_, changed in files:
        now.update(b'%s\0%d %d\n' % (path, bytes_, changed))
    now, until = now.hexdigest(), max(until, clock() + LEAST_S)
    done = done if now == mark and 0 <= done <= count else 0
    answer = lambda lacks=None: {'mark': now, 'done': done, 'of': [count, total], 'lacks': lacks and lacks.decode('utf-8', 'replace')}
    seen = {}                                                          # folder: (is all of it there, what its list shows)

    def look(folder):
        first, own, end, bytes_, _below = folders[folder]
        if end - first > FEW and not among(again, folder) and listed(ask(folder)) == [end - first, bytes_]:
            return True, {}
        rows = {} if own == first else names(folder)                   # only a list says what is in the bin there
        return False, names(folder) if rows is None else rows

    def held(file):
        path, *is_ = file
        rows, said = seen[os.path.dirname(path)][1], ''
        if rows is None:
            return None
        row = rows.get(os.path.basename(path))
        if row and row[2]:
            return False                                               # thrown away there
        if row and list(row[:2]) == is_:
            return True
        for _try in range(2):
            if same(said := ask(path), *is_):
                return True
        return False if NONE.search(said) or '<item size=' in said else None

    pool = concurrent.futures.ThreadPoolExecutor(TURNS_AT_ONCE)
    try:
        begun = done
        while done < count and (done == begun or clock() < until):      # a slow server: each question gets further all the same
            # The folders that the next file is in, from the outside: the first that starts with it is asked for in one go.
            above = [os.path.dirname(files[done][0])]
            while above[0] not in roots:
                above.insert(0, os.path.dirname(above[0]))
            starts = [folder for folder in above if folders[folder][0] == done and not (folder in seen and not seen[folder][0])] or above[-1:]
            folder = starts[0]
            if folder not in seen:
                beside = [folder] if folder in roots or folders[folder][0] < done else [
                    sub for sub in folders[os.path.dirname(folder)][4] if folders[sub][0] >= done and sub not in seen][:TURNS_AT_ONCE]
                seen.update(zip(beside, pool.map(look, beside)))
            elif seen[folder][0]:
                done = folders[folder][2]
            else:
                some = files[done:min(folders[folder][1], done + 3 * TURNS_AT_ONCE)]
                for file, there in zip(some, list(pool.map(held, some))):
                    if not there:                                      # without an answer the next question starts here
                        return answer(file[0] if there is False else None)
                    done += 1
        return answer()
    finally:
        pool.shutdown(cancel_futures=True)


def listed(said):
    """The files and bytes in a folder's properties; none when there is no such folder, None when it is no answer."""
    count, size = re.search(r'<item files_count="(\d+)"', said), re.search(r'<item size="(\d+) bytes"', said)
    return [int(count[1]), int(size[1])] if count and size else [0, 0] if NONE.search(said) else None


def indexed(db, folder, refused=()):
    """The files and bytes below a folder in the client's index, without the refused files. The index writes names in quotes,
    folders with a slash at the end."""
    below = os.fsencode(f"'{folder}/")
    files, size = db.execute('select count(*), coalesce(sum(f.FILE_SIZE), 0) from ibfolder d join ibfile f on f.DIRID = d.DIRID '
                             'where d.NAME >= cast(? as text) and d.NAME < cast(? as text)', (below, below[:-1] + b'0')).fetchone()
    for path in {os.fsencode(p) for p in refused if p.startswith(folder + '/')}:
        place, name = path.rsplit(b'/', 1)
        for quoted, bytes_ in db.execute('select f.NAME, f.FILE_SIZE from ibfolder d join ibfile f on f.DIRID = d.DIRID '
                                         'where d.NAME = cast(? as text)', (b"'" + place + b"/'",)):
            if bytes(quoted)[1:-1] == name:
                files, size = files - 1, size - bytes_
    return [files, size]


def questions(counts, samples, chosen, folders, ask, places={}):
    """Every question, asked again once when it had no answer."""
    def twice(path, read):
        said = read(ask(path))
        return read(ask(path)) if said is None else said
    with concurrent.futures.ThreadPoolExecutor(AT_ONCE) as pool:
        there = dict(zip(chosen, pool.map(lambda path: twice(path, lambda said: stored(said, chosen[path], path, places)), chosen)))
        many = list(pool.map(lambda folder: twice(os.fsencode(folder), listed), folders))
    def window(count, sample):
        seen = [there[path] for path in sample]
        return {'sent': count, 'asked': len(seen), 'shown': seen.count(True), 'unanswered': seen.count(None),
                'absent': [path.decode('utf-8', 'replace') for path in sample if there[path] is False][:5]}
    return {'windows': [window(count, sample) for count, sample in zip(counts, samples)], 'listed': dict(zip(folders, many))}


def main(container, wanted):
    wanted = json.loads(wanted)
    since, untils, folders = wanted['since'], sorted(wanted['untils']), wanted['folders']
    base = subprocess.run(['docker', 'volume', 'inspect', 'idrive-config', '--format', '{{.Mountpoint}}'],
                          capture_output=True, text=True, check=True).stdout.strip()
    found = glob.glob(glob.escape(base) + '/user_profile/root/*@*/Backup/DefaultBackupSet')
    if len(found) != 1:
        raise ValueError(f'{len(found)} backup sets found')
    user = found[0].split('/')[-3]
    logs = logs_since(found[0], 0)
    sent = pick(lambda: sent_files([log for log in logs if os.stat(log[1]).st_mtime >= since], since), untils, SAMPLE)

    def client(*command, errors='replace'):
        """What the client's own program answers. Its login is used by path, inside the container."""
        try:
            return subprocess.run(['docker', 'exec', container, 'timeout', str(ANSWER_S), f'{CLIENT}/idevsutil_dedup',
                                   f'--password-file={CLIENT}/user_profile/root/{user}/.userInfo/IDPWD', '--encode',
                                   f'--timeout={ANSWER_S}', '--xml-output', *command],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=ANSWER_S + 10).stdout.decode('utf-8', errors)
        except subprocess.TimeoutExpired:
            return ''

    def one(pattern, text, what):
        hits = set(re.findall(pattern, text))
        if len(hits) != 1:
            raise ValueError(f'{len(hits)} answers for {what}')
        return hits.pop()
    server = one(r'cmdUtilityServerIP="([\d.]+)"', client('--getServerAddress', user), 'the address of the server')
    with open(logs[-1][1], 'rb') as log:              # the client says in every log which of the account's devices it writes to
        place = one(r'Backup location: ([^\]\s]+)', log.read(20000).decode('utf-8', 'replace'), 'the backup location')
    device = one(rf'device_id="(\w+)" nick_name="{re.escape(place)}"', client('--list-device', f'{user}@{server}::home/'), 'this device')
    ask = lambda path: client('--properties', f'--device-id=5c0b{device}4b5z', os.fsencode(f'{user}@{server}::home') + path)
    said = questions(*sent, folders, ask, wanted.get('places') or {})
    names = lambda path: names_in(client('--auth-list', f'--device-id=5c0b{device}4b5z', os.fsencode(f'{user}@{server}::home') + path, errors='surrogateescape'))
    again = sent_again(logs, [*folders, *(name for run in (wanted.get('turns') or {}).values() for name, _here in run[0])])
    said['again'] = {folder: among(again, os.fsencode(folder)) for folder in folders}
    until, said['turns'] = time.monotonic() + TURN_S, {}
    for scope, run in (wanted.get('turns') or {}).items():
        if time.monotonic() < until:
            said['turns'][scope] = in_turns(*run, ask, names, until, wanted['refused'], again=again)
    db = sqlite3.connect(f'file:{found[0]}/cdp.ibenc_2.0?mode=ro', uri=True, timeout=60)
    db.text_factory = bytes
    print(json.dumps(dict(said, indexed={folder: indexed(db, folder, wanted['refused']) for folder in folders})))


if __name__ == '__main__':
    main(*sys.argv[1:])
