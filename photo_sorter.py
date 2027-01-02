#!/usr/bin/env python3
"""Photo sorter: go through a shoot and mark each photo Favorite (to edit), iCloud (memory) or No.

Shoots: originals are only ever read. "Divide" adds copies inside the shoot folder: Favorites (RAW and JPEG)
and iCloud/JPEG, iCloud/RAW, iCloud/Videos. Choices live in ~/photo-sorter/data, previews in
~/.cache/photo-sorter.

Delete moves the marked photos of a shoot (RAW, JPEG, exact copies, Divide's copies) to the laptop's Trash.

Edited: finished photos from ROOT/Edited. The chosen ones are copied to Favorites/YEAR/MONTH, the
website is rebuilt with its own build.py, and Publish pushes it to GitHub, which puts it online.

Import: copies what is new on a camera card into Photos/DATE NAME and compares every copy with the card.
The card itself is only ever read.
"""
import argparse, hashlib, json, os, re, shutil
import subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse
import numpy as np
from PIL import Image, ImageOps

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser('~')
env = os.environ.get
DATA = env('PS_DATA', f'{HERE}/data')
try:                               # personal settings, never uploaded: see config.example.json
    with open(f'{DATA}/config.json') as f:
        CONFIG = json.load(f)
except FileNotFoundError:
    CONFIG = {}
ROOT = os.path.expanduser(CONFIG.get('root') or '~/Photography')
LIB = env('PS_LIBRARY', f'{ROOT}/Photos')
EDITED = env('PS_EDITED', f'{ROOT}/Edited')
FAVS = env('PS_FAVORITES', f'{ROOT}/Favorites')   # what the website is built from
SITE = env('PS_SITE', f'{ROOT}/website')
CLOUD = CONFIG.get('cloud', '')    # name of the service that syncs ROOT, only used in messages
CACHE = env('PS_CACHE', f'{HOME}/.cache/photo-sorter')
MINE = ('Favorites', 'iCloud')     # folders that Divide makes inside a shoot
PORT = int(env('PS_PORT', '8765'))
JPG = {'.jpg', '.jpeg', '.png'}
RAW = {'.arw', '.cr2', '.cr3', '.dng', '.nef', '.raf'}
VID = {'.mov', '.mp4', '.m4v', '.avi', '.mts'}
SIDE = {'.xmp', '.thm', '.txt', '.ds_store'}
ID = re.compile(r'[0-9a-f]{32}')
for d in (DATA, CACHE):
    os.makedirs(d, exist_ok=True)

lock = threading.RLock()          # choices, settings, file index
last_seen = time.time()
batches, items = {}, {}           # folder name -> batch, id -> item
finals = {}                       # id -> item, for finished photos in Edited and Favorites
indexed = threading.Event()       # every shoot has been read once
batch_locks = {}


def load(name, default):
    try:
        with open(f'{DATA}/{name}') as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(path, obj):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, 'w') as f:
        json.dump(obj, f, ensure_ascii=False, indent=0)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


choices = load('choices.json', {})       # id -> {f, i, n, file, folder}
place = load('place.json', {})             # last: shoot opened last, at: shoot -> photo seen last
settings = load('settings.json', {'shift': {}})   # shift: folder -> camera -> hours
try:
    with open(f'{CACHE}/files.json') as f:
        fileinfo = json.load(f)          # path -> {sig, md5, dt, cam}
except (FileNotFoundError, ValueError):
    fileinfo = {}


# ---------- reading a folder ----------
def md5(path):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        while b := f.read(1 << 20):
            h.update(b)
    return h.hexdigest()


def info(paths):
    """Checksum, date and camera of each file, remembered until the file changes."""
    todo = {}
    for p in paths:
        s = os.stat(p)
        sig = [s.st_size, s.st_mtime_ns]
        if fileinfo.get(p, {}).get('sig') != sig:
            todo[p] = sig
    if todo:
        names = list(todo)
        with ThreadPoolExecutor(8) as ex:
            sums = list(ex.map(md5, names))
        with tempfile.NamedTemporaryFile('w', suffix='.args') as a:
            a.write('\n'.join(names))
            a.flush()
            r = subprocess.run(['exiftool', '-j', '-q', '-d', '%Y-%m-%dT%H:%M:%S', '-Model',
                                '-DateTimeOriginal', '-CreateDate', '-@', a.name],
                               capture_output=True, text=True)
        meta = {m['SourceFile']: m for m in json.loads(r.stdout or '[]')}
        with lock:
            for p, m5 in zip(names, sums):
                m = meta.get(p, {})
                dt = str(m.get('DateTimeOriginal') or m.get('CreateDate') or '')
                try:
                    datetime.fromisoformat(dt)
                except ValueError:
                    dt = datetime.fromtimestamp(os.stat(p).st_mtime).isoformat(timespec='seconds')
                fileinfo[p] = {'sig': todo[p], 'md5': m5, 'dt': dt, 'cam': str(m.get('Model', 'Unknown camera'))}
            save(f'{CACHE}/files.json', fileinfo)
    return {p: fileinfo[p] for p in paths}


def folders():
    if not os.path.isdir(LIB):
        return []
    return [e.name for e in os.scandir(LIB) if e.is_dir() and not e.name.startswith('.')]


def scan(name):
    with lock:
        bl = batch_locks.setdefault(name, threading.Lock())
    with bl:
        for n in range(3):
            try:
                return _scan(name)
            except FileNotFoundError:                         # the sync took a file away while we were looking: look again
                if n == 2:
                    raise
                time.sleep(0.5)


def renamed(name):
    """When a shoot's folder gets another name, its dates, place and list of copies move along."""
    ino = os.stat(f'{LIB}/{name}').st_ino
    with lock:
        known = place.setdefault('folders', {})
        if known.get(name) == ino:
            return
        was = next((n for n, i in known.items() if i == ino and n != name and not os.path.isdir(f'{LIB}/{n}')), None)
        if was:                                               # the number can also be handed out again, so compare what is inside
            old = {os.path.basename(p) for p in fileinfo if p.startswith(f'{LIB}/{was}/')}
            new = {f for _, _, fs in os.walk(f'{LIB}/{name}') for f in fs}
            if not old or len(old & new) * 2 < len(old):
                was = None
        if was and not divide_lock.acquire(blocking=False):
            return                                            # a Divide is writing the same lists: next time
        if was:
            log = load('divided.json', {})
            for d in (settings['shift'], log, place.get('at', {})):
                if was in d and name not in d:
                    d[name] = d.pop(was)
            for c in choices.values():
                if c.get('folder') == was:
                    c['folder'] = name
            if place.get('last') == was:
                place['last'] = name
            save(f'{DATA}/divided.json', log)
            save(f'{DATA}/settings.json', settings)
            save(f'{DATA}/choices.json', choices)
            known.pop(was)
            batches.pop(was, None)
            divide_lock.release()
        known[name] = ino
        save(f'{DATA}/place.json', place)


def _scan(name):
    if name not in folders():
        raise KeyError(name)
    renamed(name)
    jpg, raw, vid, other, empty = [], [], [], [], []
    for r, ds, fs in os.walk(f'{LIB}/{name}'):
        ds[:] = sorted(d for d in ds if not d.startswith('.'))
        for f in sorted(fs):
            p, e = os.path.join(r, f), os.path.splitext(f)[1].lower()
            if f.startswith('.') or e in SIDE:
                continue
            if os.path.getsize(p) == 0:
                empty.append(f)
                continue
            (jpg if e in JPG else raw if e in RAW else vid if e in VID else other).append(p)
    st = lambda p: os.path.splitext(os.path.basename(p))[0]
    mine = lambda p: os.path.relpath(p, f'{LIB}/{name}').split(os.sep)[0] in MINE
    outside = {st(p) for p in jpg + raw + vid if not mine(p)}
    # Copies made by Divide are not new photos. Anything else in those folders is still shown.
    ours = lambda p: mine(p) and (st(p) in outside or re.sub(r' [0-9a-f]{4}$', '', st(p)) in outside)
    jpg, raw, vid = ([p for p in l if not ours(p)] for l in (jpg, raw, vid))
    base = lambda s: re.sub(r'( \d+| \(\d+\))$', '', s)      # "IMG_1 1" is a second copy of "IMG_1"
    stems = {}
    for p in jpg:
        stems.setdefault(st(p), []).append(p)
    beside = {(os.path.dirname(p), st(p)) for p in jpg}
    lone = [p for p in raw if (os.path.dirname(p), st(p)) not in beside]   # RAWs without a JPG next to them
    meta = info(jpg + vid + lone)
    out = {}
    for p in jpg + vid:
        m = meta[p]
        it = out.get(m['md5'])
        if it:
            it['copies'] += 1
            it['dirs'].add(os.path.dirname(p))
            if len(os.path.basename(p)) < len(it['file']):   # show the plain name, not "IMG_1 1"
                it['path'], it['file'] = p, os.path.basename(p)
            continue
        out[m['md5']] = dict(id=m['md5'], path=p, file=os.path.basename(p), dt=m['dt'], cam=m['cam'],
                             kind='video' if p in vid else 'photo', raws=[], copies=0, folder=name, dirs={os.path.dirname(p)})
    by = {}
    for it in out.values():
        if it['kind'] == 'photo':
            by.setdefault(st(it['path']), []).append(it)
    twin = 0
    for p in raw:
        s = st(p)
        # Its JPG is the one next to it, or one elsewhere in the shoot that was taken in the same second.
        own = [it for it in by.get(s, []) if (os.path.dirname(p) in it['dirs'] if p not in meta else
                                              (it['cam'], it['dt']) == (meta[p]['cam'], meta[p]['dt']))]
        if own or p not in meta:                             # not in meta: the RAW of an exact second copy
            for it in own:
                it['raws'].append(p)
            continue
        mate = next((q for q in raw if q != p and st(q) == base(s)), None)
        if mate and base(s) in stems and os.path.getsize(mate) == os.path.getsize(p) and md5(mate) == meta[p]['md5']:
            twin += 1                                        # exact second copy of a RAW we already have
            continue
        m = meta[p]
        if m['md5'] in out:
            twin += 1
            continue
        out[m['md5']] = dict(id=m['md5'], path=p, file=os.path.basename(p), dt=m['dt'], cam=m['cam'],
                             kind='raw', raws=[p], copies=0, folder=name)
    lst = list(out.values())
    b = dict(name=name, shift=shifts(name, lst), items=lst, empty=empty,
             other=[os.path.basename(p) for p in other],
             dup=sum(i['copies'] for i in lst) + twin, files=len(jpg) + len(raw) + len(vid))
    lst.sort(key=lambda i: (when(b, i), i['file']))
    with lock:
        batches[name] = b
        items.update(out)
    return b


def shifts(name, lst):
    """Hours to add per camera. A folder that starts with a date tells when a camera clock is wrong."""
    saved = settings['shift'].get(name, {})
    res = {}
    m = re.match(r'(\d{4}-\d\d-\d\d)', name)
    for cam in sorted({i['cam'] for i in lst}):
        dts = sorted(datetime.fromisoformat(i['dt']) for i in lst if i['cam'] == cam)
        hours, how = 0, ''
        day = timedelta(days=1)                               # a shoot of several days, named after any of them, is fine
        if m and not dts[0].date() - day <= datetime.fromisoformat(m[1]).date() <= dts[-1].date() + day:
            hours = (datetime.fromisoformat(m[1]).date() - dts[0].date()).days * 24
            how = 'guess'
        if cam in saved:
            hours, how = saved[cam], 'saved'
        res[cam] = dict(hours=hours, how=how, first=dts[0].isoformat(), last=dts[-1].isoformat(), n=len(dts),
                        id=min((i for i in lst if i['cam'] == cam), key=lambda i: datetime.fromisoformat(i['dt']))['id'])
    return res


def when(b, i):
    return (datetime.fromisoformat(i['dt']) + timedelta(hours=b['shift'][i['cam']]['hours'])).isoformat()


def sug_for(name):
    try:                                  # written by a Claude agent, see AGENT.md; a broken file must not stop the app
        d = load('suggestions.json', {}).get(name, {})
        return {k: v for k, v in d.items() if isinstance(v, dict)}
    except (ValueError, AttributeError):
        return {}


def view(b):
    sug, pub = sug_for(b['name']), []
    for i in b['items']:
        c = choices.get(i['id'], {})
        s = sug.get(i['file'].rsplit('.', 1)[0], {})
        pub.append(dict(id=i['id'], file=i['file'], dt=when(b, i), kind=i['kind'], raw=bool(i['raws']),
                        f=c.get('f', False), i=c.get('i', False), n=c.get('n', False), x=c.get('x', False),
                        sf=s.get('f', False), si=s.get('i', False), note=s.get('note', '')))
    return dict(name=b['name'], items=pub, at=place.get('at', {}).get(b['name']), shift=b['shift'], empty=b['empty'], other=b['other'],
                dup=b['dup'], files=b['files'], out=f"{LIB}/{b['name']}",
                divided=any(os.path.isdir(f"{LIB}/{b['name']}/{m}") for m in MINE))


# ---------- previews ----------
shot_info = {}


def shot_settings(it):
    """ISO, shutter and so on, as short texts. An old manual lens tells the camera nothing, so it gets no aperture."""
    if it['id'] not in shot_info:
        r = subprocess.run(['exiftool', '-j', '-q', '-Model', '-LensModel', '-FocalLength#', '-FNumber#', '-ExposureTime#', '-ISO#',
                            '-ExposureCompensation#', it['path']], capture_output=True, text=True)
        m = (json.loads(r.stdout or '[]') or [{}])[0]

        def num(k):
            try:
                return float(m.get(k) or 0)
            except (TypeError, ValueError):
                return 0
        t, f, mm, ev = num('ExposureTime'), num('FNumber'), num('FocalLength'), num('ExposureCompensation')
        lens = str(m.get('LensModel') or '').strip(' -')
        out = [f"ISO {num('ISO'):g}" if num('ISO') else '', '' if not t else f'1/{round(1 / t)} s' if t < 0.3 else f'{t:g} s',
               f'f/{f:g}' if f and mm else '', f'{mm:g} mm' if mm else '', f'{ev:+.1f} EV' if abs(ev) > 0.05 else '']
        shot_info[it['id']] = dict(main=[x for x in out if x], lens=lens or ('' if mm or not t else 'Manual lens'), cam=str(m.get('Model') or ''))
    return shot_info[it['id']]


make_locks = [threading.Lock() for _ in range(64)]


def embedded(it):
    """The full JPG stored inside a RAW file."""
    for tag in ('-JpgFromRaw', '-PreviewImage'):
        r = subprocess.run(['exiftool', '-b', tag, it['path']], capture_output=True)
        if r.stdout[:2] == b'\xff\xd8':
            return r.stdout
    raise ValueError('no picture inside ' + it['file'])


def preview(it, size):
    dst = f"{CACHE}/{it['id']}-{size}.jpg"
    if os.path.exists(dst):
        return dst
    with make_locks[int(it['id'][:4], 16) % 64]:
        if os.path.exists(dst):
            return dst
        tmp = f'{dst}.{threading.get_ident()}.tmp.jpg'
        if it['kind'] == 'video':
            for ss in ('2', '0'):
                subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', ss, '-i', it['path'], '-frames:v', '1',
                                '-vf', f'scale={size}:{size}:force_original_aspect_ratio=decrease', tmp])
                if os.path.exists(tmp):
                    break
        else:
            if it['kind'] == 'raw':
                import io
                im = Image.open(io.BytesIO(embedded(it)))
                if im.getexif().get(274, 1) == 1:            # preview without its own rotation: use the RAW's
                    o = subprocess.run(['exiftool', '-n', '-s3', '-IFD0:Orientation', it['path']],
                                       capture_output=True, text=True).stdout.strip()
                    if o.isdigit() and int(o) != 1 and im.width > im.height:
                        im.getexif()[274] = int(o)
            else:
                im = Image.open(it['path'])
            im.draft('RGB', (size, size))
            im = ImageOps.exif_transpose(im).convert('RGB')
            im.thumbnail((size, size), Image.LANCZOS)
            im.save(tmp, quality=82 if size < 9999 else 92, progressive=True)
        os.replace(tmp, dst)
    return dst


def playable(it):
    """A copy of a video that the window can always play: same picture, sound as AAC."""
    dst = f"{CACHE}/{it['id']}.mp4"
    with make_locks[int(it['id'][:4], 16) % 64]:
        if not os.path.exists(dst):
            tmp = dst + '.tmp.mp4'
            codec = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=codec_name',
                                    '-of', 'csv=p=0', it['path']], capture_output=True, text=True).stdout.strip()
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', it['path'], '-map', '0:v:0', '-map', '0:a:0?', '-c:v',
                            *(['copy'] if codec == 'h264' else ['libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p']),
                            '-c:a', 'aac', '-b:a', '160k', '-movflags', '+faststart', tmp], check=True)
            os.replace(tmp, dst)
    return dst


def warm(b):
    def go(i):
        try:
            preview(i, 700)
        except Exception as e:
            print('preview', i['file'], e, file=sys.stderr)
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(go, b['items']))


# ---------- near-identical shots ----------
looks = {}                        # id -> (small picture to compare, sharpness)
try:
    with open(f'{CACHE}/looks.json') as f:
        looks = {k: (np.array(v[0], dtype=np.float32), v[1]) for k, v in json.load(f).items()}
except (FileNotFoundError, ValueError):
    pass
stack_cache = {}


def look(it):
    if it['id'] not in looks:
        with Image.open(preview(it, 2000)) as im:
            g = im.convert('L')
        big = np.asarray(g, dtype=np.float32)
        lap = np.abs(4 * big[1:-1, 1:-1] - big[:-2, 1:-1] - big[2:, 1:-1] - big[1:-1, :-2] - big[1:-1, 2:])
        h, w = (lap.shape[0] // 60) * 60, (lap.shape[1] // 60) * 60
        tiles = lap[:h, :w].reshape(h // 60, 60, w // 60, 60).mean(axis=(1, 3))
        sharp = float(np.sort(tiles.ravel())[-max(1, tiles.size // 10):].mean())     # the sharpest tenth of the frame
        small = np.asarray(g.resize((36, 24) if g.width >= g.height else (24, 36), Image.BOX), dtype=np.float32)
        looks[it['id']] = (small, sharp)
    return looks[it['id']]


def alike(a, b):
    """1 = the same view. Allows for the frame having moved a little between shots."""
    if a.shape != b.shape:
        return 0
    best, (h, w) = 0, a.shape
    for dy in range(-4, 5):
        for dx in range(-4, 5):
            p = a[max(0, dy):h + min(0, dy), max(0, dx):w + min(0, dx)]
            q = b[max(0, -dy):h + min(0, -dy), max(0, -dx):w + min(0, -dx)]
            p, q = p - p.mean(), q - q.mean()
            best = max(best, float((p * q).sum() / (np.sqrt((p * p).sum() * (q * q).sum()) + 1e-6)))
    return best


ALIKE, GAP = 0.80, 120            # how similar, and at most how many seconds apart


def stacks(name):
    """Runs of near-identical photos, sharpest first."""
    b = batches.get(name) or scan(name)
    pics = [i for i in b['items'] if i['kind'] != 'video']
    key = tuple(i['id'] for i in pics)
    if stack_cache.get(name, (None,))[0] == key:
        return stack_cache[name][1]

    def safe(i):
        try:
            return look(i)
        except Exception as e:
            print('look', i['file'], repr(e), file=sys.stderr)
    had = len(looks)
    with ThreadPoolExecutor(6) as ex:
        seen = dict(zip(key, ex.map(safe, pics)))
    if len(looks) != had:
        with lock:
            save(f'{CACHE}/looks.json', {k: [v[0].astype(int).tolist(), round(v[1], 3)] for k, v in list(looks.items())})
    res, run = [], []
    for cam in {i['cam'] for i in pics}:
        for i in sorted((i for i in pics if i['cam'] == cam), key=lambda i: (i['dt'], i['file'])):
            near = run and run[-1]['cam'] == cam and seen[i['id']] and (
                datetime.fromisoformat(i['dt']) - datetime.fromisoformat(run[-1]['dt'])).total_seconds() <= GAP
            if near and max(alike(seen[r['id']][0], seen[i['id']][0]) for r in run[-3:] if seen[r['id']]) >= ALIKE:
                run.append(i)
                continue
            res.append(run)
            run = [i] if seen[i['id']] else []
    res.append(run)
    out = [sorted((i['id'] for i in r), key=lambda k: -seen[k][1]) for r in res if len(r) > 1]
    stack_cache[name] = (key, out)
    return out


# ---------- edited photos and the website ----------
site_lock = threading.RLock()


def site_state():
    return dict({'picks': [], 'drops': [], 'sent': {}, 'waiting': []}, **load('site.json', {}))


def true_date(m):
    """When an edited photo was taken, corrected if its camera's clock was wrong in that shoot."""
    for b in list(batches.values()):
        s = b['shift'].get(m['cam'])
        if s and s['hours'] and s['first'] <= m['dt'] <= s['last']:
            if any(i['dt'] == m['dt'] and i['cam'] == m['cam'] for i in b['items']):
                return datetime.fromisoformat(m['dt']) + timedelta(hours=s['hours']), s['hours']
    return datetime.fromisoformat(m['dt']), 0


def landing(to, same, taken):
    """Where in Favorites a photo goes: (path, whether an older version of it is there now). same: this photo's camera
    and time, as taken and corrected. taken: path without its ending -> path, camera and time of what is there."""
    base, e = os.path.splitext(to)
    n, s = 1, base
    while True:
        there = taken.get(s.lower())                          # the website and cloud drives ignore capitals and the ending
        if not there:
            return s + e, False
        if there[1:] in same or 'Unknown camera' in (there[1], same[0][0]):
            return there[0], True
        n += 1                                                # a different photo with the same name
        s = f'{base}_{n}'


def edited():
    indexed.wait(120)                                         # the shoots tell which camera's clock was wrong
    ed, fav, other = [], [], []
    for top, lst in ((EDITED, ed), (FAVS, fav)):
        for r, ds, fs in os.walk(top):
            ds[:] = sorted(d for d in ds if not d.startswith('.'))
            for f in sorted(fs):
                p, e = os.path.join(r, f), os.path.splitext(f)[1].lower()
                if f.startswith('.') or e in SIDE or not os.path.getsize(p):
                    continue
                (lst if e in ('.jpg', '.jpeg') else other).append(p)
    meta, st = info(ed + fav), site_state()
    on = {meta[p]['md5']: os.path.relpath(p, FAVS) for p in fav}
    names = {os.path.relpath(p, FAVS).lower() for p in fav}
    taken = {os.path.splitext(os.path.relpath(p, FAVS))[0].lower(): (os.path.relpath(p, FAVS), meta[p]['cam'], meta[p]['dt']) for p in fav}
    out = {}
    for p in ed + fav:
        m = meta[p]
        if m['md5'] in out:
            continue
        if p in fav and any(s['to'] == on[m['md5']] for s in st['sent'].values()):
            continue                                          # our own copy with a corrected date: shown as its original
        d, h = true_date(m)
        f = os.path.basename(p)
        to, other_ = landing(f'{d:%Y/%m}/{f}', [(m['cam'], d.isoformat()), (m['cam'], m['dt'])], taken)
        sent = st['sent'].get(m['md5'], {}).get('to')
        live = on.get(m['md5']) or (sent if sent and sent.lower() in names else None)
        folder = os.path.relpath(os.path.dirname(p), EDITED) if p in ed else 'Only in Favorites'
        out[m['md5']] = dict(id=m['md5'], path=p, file=f, dt=d.isoformat(), cam=m['cam'], kind='photo', raws=[], hours=h,
                             folder='Edited', group='Not in a folder' if folder == '.' else folder, to=live or to,
                             live=bool(live), d=bool(live) and m['md5'] in st['drops'],
                             soon=any(x['id'] == m['md5'] and not x.get('drop') for x in st['waiting']),
                             gone=not live and any(x['id'] == m['md5'] and x.get('drop') for x in st['waiting']), other=not live and other_, w=not live and m['md5'] in st['picks'])
    with lock:
        finals.update(out)
    for i in out.values():
        i['insta'] = i['group'].split('/')[0].lower() == 'instagram' or bool(re.search(r'_insta(gram)?$', os.path.splitext(i['file'])[0], re.I))
    keys = ('id', 'file', 'dt', 'kind', 'insta', 'group', 'to', 'live', 'soon', 'gone', 'd', 'other', 'w')
    newest = {}
    for i in out.values():
        newest[i['group']] = max(newest.get(i['group'], ''), i['dt'])
    lst = sorted(out.values(), key=lambda i: (i['dt'], i['file']))
    lst.sort(key=lambda i: (i['group'] != 'Only in Favorites', newest[i['group']], i['group']), reverse=True)
    return dict(name='Edited', edited=True, items=[{k: i[k] for k in keys} for i in lst], other=[os.path.basename(p) for p in other],
                waiting=sum(not x.get('drop') for x in st['waiting']), dropped=sum(bool(x.get('drop')) for x in st['waiting']), unsent=not_online())


def git(*a, ok=False):
    g = f'{SITE}/.git'
    if os.path.exists(f'{g}/HEAD') and not os.path.exists(f'{g}/index') and a[0] != 'read-tree':
        git('read-tree', 'HEAD', ok=True)                     # a sync tool can set git's index aside; this makes it again, files stay as they are
    e = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_SSH_COMMAND='ssh -o BatchMode=yes -o ConnectTimeout=15')
    r = subprocess.run(['git', '-C', SITE, *a], capture_output=True, text=True, env=e, timeout=300)
    if r.returncode and not ok:
        raise RuntimeError(f'Git said: {(r.stderr or r.stdout).strip()[-300:]}')
    return r.stdout.strip() if not r.returncode else ''


WEB_FILES = ('order.txt', 'captions.txt', 'collections.txt')
PAGES = ('photos', 'index.html', 'about.html', 'months.html')


def not_online():
    """Changes to the pages on this laptop that were not published yet."""
    return git('rev-list', '--count', '@{u}..HEAD', ok=True) not in ('', '0') or bool(
        git('status', '--porcelain', '--', *PAGES, *WEB_FILES, ok=True))


def rebuild(*more):
    r = subprocess.run([sys.executable, f'{SITE}/build.py', *more], capture_output=True, text=True, cwd=SITE)
    if r.returncode:
        raise RuntimeError('The website could not be rebuilt: ' + r.stderr.strip()[-300:])
    return r.stdout


def web_view():
    """What is on the website on this laptop, section by section, the way build.py puts it."""
    with site_lock:
        try:
            site = json.loads(rebuild('--list', '--collections').strip().splitlines()[-1])
            groups, colls = site['groups'], site['collections']
        except (ValueError, IndexError, TypeError):
            raise RuntimeError('This website can’t be arranged here yet: its build.py has no --list --collections option.')
        st = site_state()
        out = [w for w in st['waiting'] if w.get('drop')]
        now = {m['md5'] for m in info(edited_files() + edited_files(FAVS)).values()}
        return dict(groups=groups, collections=colls, picks=sum(k in now for k in st['picks']), drops=sum(k in now or k in st['sent'] for k in st['drops']), waiting=len(st['waiting']) - len(out), dropped=len(out),
                    changed=[f for f in WEB_FILES if git('status', '--porcelain', '--', f, ok=True)], unsent=not_online())


def web_write(name, text):
    p = f'{SITE}/{name}'
    fd, tmp = tempfile.mkstemp(dir=CACHE)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    shutil.move(tmp, p)


def web_lines(name):
    try:
        with open(f'{SITE}/{name}', encoding='utf-8') as f:
            return f.read().splitlines()
    except FileNotFoundError:
        return []


def web_save(order, captions):
    """order: every photo of one section, in the new order. captions: photo -> text, empty to take it away."""
    with site_lock:
        known = {p['source'] for g in json.loads(rebuild('--list').strip().splitlines()[-1]) for p in g['photos']}
        if not set(order) | set(captions) <= known or len(set(order)) != len(order):
            raise RuntimeError('The website changed in the meantime. Open this tab again.')
        if order:
            kept = [l for l in web_lines('order.txt') if l.strip() and not l.startswith('#') and l.strip().lower() not in order]
            web_write('order.txt', '\n'.join(['# Order of the photos inside their section. Photo sorter writes this file.', *kept, *order]) + '\n')
        if captions:
            lines = web_lines('captions.txt')
            for k, text in captions.items():
                text = ' '.join(str(text).split())[:500]
                mine = [n for n, l in enumerate(lines) if not l.strip().startswith('#') and l.split(':', 1)[0].strip().lower() == k]
                new = [f'{k}: {text}'] if text else []
                if mine:
                    lines[mine[0]:mine[0] + 1] = new
                    for n in reversed(mine[1:]):
                        del lines[n + len(new) - 1]
                else:
                    lines += new
            web_write('captions.txt', '\n'.join(lines) + '\n')
        return web_view()


def web_collections(colls):
    """All collections in their order: [{name, photos}]. One without photos is kept here, but not shown on the website."""
    with site_lock:
        known = {p['source'] for g in web_view()['groups'] for p in g['photos']}
        out, names = ['# The collections on the website: [Name], then its photos in order. Photo sorter writes this file.'], set()
        for s in colls:
            name = re.sub(r'[\[\]\x00-\x1f]', ' ', str(s['name']))
            name = ' '.join(name.split())[:60]
            if not name:
                raise RuntimeError('Give the collection a name.')
            if name.lower() in names:
                raise RuntimeError(f'There is already a collection called {name}.')
            if not set(s['photos']) <= known:
                raise RuntimeError('The website changed in the meantime. Open this tab again.')
            names.add(name.lower())
            out += ['', f'[{name}]', *dict.fromkeys(s['photos'])]
        if colls or web_lines('collections.txt'):
            web_write('collections.txt', '\n'.join(out) + '\n')
        return web_view()


def web_reset():
    """Back to the order, captions and collections that are online. What was there is kept in the app's own data."""
    with site_lock:
        for f in WEB_FILES:
            if git('status', '--porcelain', '--', f, ok=True):
                if os.path.exists(f'{SITE}/{f}'):
                    keep(f'{SITE}/{f}', 'replaced')
                if git('ls-tree', '--name-only', '@{u}', '--', f, ok=True):
                    git('checkout', '@{u}', '--', f)
                else:
                    os.remove(f'{SITE}/{f}')
        return web_view()


def keep(path, folder):
    """Put a copy of a Favorites file in the app's own data, outside the synced folder."""
    old = f"{DATA}/{folder}/{datetime.now():%Y-%m-%d_%H%M%S}-{os.path.basename(path)}"
    os.makedirs(os.path.dirname(old), exist_ok=True)
    shutil.copy2(path, old)
    if md5(old) != md5(path):
        raise RuntimeError('The safety copy failed, so nothing was changed.')
    return old


def site_prepare():
    """Copy the chosen photos into Favorites, take out the ones to remove, and rebuild the website on this laptop. Nothing goes online yet."""
    with site_lock:
        edited()
        st = site_state()
        for k in list(st['drops']):
            it = finals.get(k)
            dst = it and it['live'] and f"{FAVS}/{it['to']}"
            st['drops'].remove(k)
            if dst and os.path.isfile(dst):
                w = {'id': k, 'to': it['to'], 'drop': True, 'old': keep(dst, 'removed'), 'sent': st['sent'].pop(k, None)}
                st['waiting'].append(w)
                save(f'{DATA}/site.json', st)                 # written first, so it can always be taken back
                os.remove(dst)
        save(f'{DATA}/site.json', st)
        for k in list(st['picks']):
            edited()                                          # again for each, because the one before may have taken the name
            it = finals.get(k)
            if not it or not os.path.exists(it['path']):
                st['picks'].remove(k)
                continue
            dst, old = f"{FAVS}/{it['to']}", None
            tmp = f'{CACHE}/copy-{k}.jpg'
            shutil.copyfile(it['path'], tmp)
            if it['hours']:
                redate(tmp, it['hours'], False)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):                           # another version: keep the old one outside the synced folder
                old = keep(dst, 'replaced')
            shutil.move(tmp, dst)
            st['picks'].remove(k)
            st['sent'] = {a: b for a, b in st['sent'].items() if b['to'] != it['to']}
            st['sent'][k] = {'to': it['to']}
            st['waiting'].append({'id': k, 'to': it['to'], 'md5': md5(dst), 'old': old})
            save(f'{DATA}/site.json', st)
        rebuild()
    return edited()


def site_undo():
    """Take back what was prepared but not published."""
    with site_lock:
        st = site_state()
        for w in reversed(st['waiting']):
            dst = f"{FAVS}/{w['to']}"
            if w.get('drop'):
                if not os.path.exists(dst):
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.copy2(w['old'], dst)
                if w['sent']:
                    st['sent'][w['id']] = w['sent']
                st['drops'].append(w['id'])
                continue
            if os.path.exists(dst) and md5(dst) == w['md5']:  # only if it is still exactly our copy
                shutil.copy2(w['old'], dst) if w['old'] else os.remove(dst)
                st['sent'].pop(w['id'], None)
                if w['id'] not in st['picks']:
                    st['picks'].append(w['id'])
        st['waiting'] = []
        save(f'{DATA}/site.json', st)
        rebuild()
    return edited()


def site_publish():
    with site_lock:
        st = site_state()
        try:
            git('fetch')
        except RuntimeError as e:
            print('fetch', e, file=sys.stderr)
            raise RuntimeError('I could not reach GitHub, so nothing went online. Check the internet and try again.')
        rebuild()
        if git('rev-list', '--count', 'HEAD..@{u}') != '0':
            raise RuntimeError('The website was changed from somewhere else. Ask Claude to bring the two together first.')
        ours = [f for f in (*PAGES, 'build.py', 'style.css', 'README.md', *WEB_FILES) if os.path.exists(f'{SITE}/{f}') or git('ls-files', '--', f)]
        texts = [w for f, w in zip(WEB_FILES, ('order', 'captions', 'collections')) if git('status', '--porcelain', '--', f, ok=True)]
        git('add', '-A', '--', *ours)
        if git('diff', '--cached', '--name-only', '--', *ours):
            out = sum(bool(x.get('drop')) for x in st['waiting'])
            n = [f'{w} {c} photo{"s" if c != 1 else ""}' for w, c in (('Add', len(st['waiting']) - out), ('Remove', out)) if c]
            git('commit', '-m', ', '.join(n + [f'Change {w}' for w in texts]) or 'Update website', '--', *ours)
        git('push')
        st['waiting'] = []
        save(f'{DATA}/site.json', st)
    return edited()


# ---------- finishing ----------
def redate(path, hours, video):
    sg, v = ('+' if hours > 0 else '-'), round(abs(hours) * 60)
    val = f'0:0:{v // 1440} {v % 1440 // 60}:{v % 60}:0'
    tags = ['AllDates']
    if video:
        tags += ['QuickTime:CreateDate', 'QuickTime:ModifyDate', 'TrackCreateDate', 'TrackModifyDate',
                 'MediaCreateDate', 'MediaModifyDate']
    r = subprocess.run(['exiftool', '-q', '-m', '-overwrite_original', *[f'-{t}{sg}={val}' for t in tags], path],
                       capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr.strip())


def plan(b):
    """Every copy Divide should make: (item, source or None for the JPG inside a RAW, target, hours to add)."""
    root, res, used = f"{LIB}/{b['name']}", [], {}

    def add(i, src, sub, fn, hours=0):
        t = f'{root}/{sub}/{fn}'
        if used.setdefault(t, i['id']) != i['id']:           # two different photos with the same name
            s, e = os.path.splitext(fn)
            t = f"{root}/{sub}/{s} {i['id'][:4]}{e}"
        res.append((i, src, t, hours))
    for i in b['items']:
        c, h = choices.get(i['id'], {}), b['shift'][i['cam']]['hours']
        raws = {os.path.basename(p): p for p in i['raws']}   # the same RAW in two places is copied once
        stem = os.path.splitext(i['file'])[0]
        if c.get('f') and i['kind'] != 'video':
            if i['kind'] == 'photo':
                add(i, i['path'], 'Favorites', i['file'])
            for fn, p in raws.items():
                add(i, p, 'Favorites', fn)
        if c.get('i'):
            if i['kind'] == 'video':
                add(i, i['path'], 'iCloud/Videos', i['file'], h)
            else:
                add(i, i['path'] if i['kind'] == 'photo' else None, 'iCloud/JPEG',
                    i['file'] if i['kind'] == 'photo' else stem + '.JPG', h)
            for fn, p in raws.items():
                add(i, p, 'iCloud/RAW', fn)
    return res


def divided(name):
    """What pressing Divide would do now: files to add or change, and our own copies that are no longer picked."""
    b, mine, root = scan(name), load('divided.json', {}).get(name, {}), f'{LIB}/{name}'
    todo, add = plan(b), 0
    for i, src, t, h in todo:
        old = mine.get(os.path.relpath(t, root))
        add += not os.path.exists(t) or bool(old and old[:2] != [i['id'], h] and os.path.getsize(t) == old[2])
    have = any(os.path.exists(f'{root}/{r}') for r in mine) or any(os.path.exists(t) for _, _, t, _ in todo)
    return dict(have=have, add=add, old=len(unpicked(b, mine, todo)[0]))


def unpicked(b, mine, todo):
    """Copies from an earlier Divide that are not picked any more: (can go, better left alone)."""
    root, wanted, go, leave = f"{LIB}/{b['name']}", {t for _, _, t, _ in todo}, [], []
    kept = {i['id'] for i in b['items']}                      # the original is still in the shoot
    for rel, (k, h, size) in mine.items():
        p = f'{root}/{rel}'
        if p not in wanted and os.path.exists(p):
            touched = os.path.getsize(p) != size or os.path.exists(p + '.xmp')
            (leave if touched or k not in kept else go).append(rel)
    return go, leave


divide_lock = threading.Lock()


def divide(name):
    with divide_lock:
        b = scan(name)
        root, log = f'{LIB}/{name}', load('divided.json', {})
        mine = log.setdefault(name, {})                      # copy -> [photo id, hours, size]
        todo, done, skipped, failed = plan(b), 0, 0, []
        need = sum(os.path.getsize(src or i['path']) for i, src, t, h in todo if not os.path.exists(t))
        if need > shutil.disk_usage(LIB).free - 5e9:
            raise RuntimeError('There is not enough free space on the laptop for the copies.')
        work.update(step='copying', total=len(todo))
        for k, (i, src, target, h) in enumerate(todo):
            work['done'] = k
            rel = os.path.relpath(target, root)
            old = mine.get(rel)
            if os.path.exists(target):
                if old and old[:2] == [i['id'], h] and os.path.getsize(target) == old[2]:
                    skipped += 1
                    continue
                if not old and src and not h and os.path.getsize(src) == os.path.getsize(target) and md5(src) == md5(target):
                    skipped += 1
                    continue
                if not old or os.path.getsize(target) != old[2]:   # not our copy, or changed since: leave it alone
                    failed.append(f'{rel} (a different file with that name is already there)')
                    continue
            # Built in the cache folder first, so a sync tool never sees half a file.
            tmp = f"{CACHE}/copy-{i['id']}{os.path.splitext(target)[1]}"
            try:
                if src:
                    shutil.copyfile(src, tmp)
                    if md5(src) != md5(tmp):
                        raise RuntimeError('copy does not match')
                else:
                    with open(tmp, 'wb') as f:
                        f.write(embedded(i))
                    subprocess.run(['exiftool', '-q', '-m', '-overwrite_original', '-TagsFromFile', i['path'], '-Make',
                                    '-Model', '-Orientation', '-ExifIFD:All', tmp], check=True, capture_output=True)
                if h:
                    redate(tmp, h, i['kind'] == 'video')
                t = os.stat(src).st_mtime if src and not h else datetime.fromisoformat(when(b, i)).timestamp()
                os.utime(tmp, (t, t))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                mine[rel] = [i['id'], h, os.path.getsize(tmp)]    # noted first, so the copy is always known as ours
                save(f'{DATA}/divided.json', log)
                shutil.move(tmp, target)
                done += 1
            except Exception as e:
                print('divide', rel, repr(e), file=sys.stderr)
                failed.append(rel)
                if os.path.exists(tmp):
                    os.remove(tmp)
        if any(t.startswith(f'{root}/Favorites/') for _, _, t, _ in todo):
            edited_folder(name)
        old, stale = unpicked(b, mine, todo)
        out = 0
        while old and not work_stop.is_set():                 # to the Trash, within what the sync accepts
            part = old[:max(0, delete_room())]
            if not part:
                work['step'] = 'syncing'
                if not SYNC_CMD or not sync_now() or delete_room() < 1:
                    break
                continue
            work['step'] = 'tidying'
            subprocess.run(['gio', 'trash', '--', *[f'{root}/{r}' for r in part]], capture_output=True)
            went = [r for r in part if not os.path.exists(f'{root}/{r}')]
            for r in went:
                mine.pop(r)
            out += len(went)
            save(f'{DATA}/divided.json', log)
            save(f'{DATA}/trash.json', load('trash.json', [])[-500:] + [dict(
                at=datetime.now().isoformat(' ', 'seconds'), n=len(went), files=[f'{name}/{r}' for r in went])])
            old = old[len(part):]
            stale += [r for r in part if r not in went]
        return dict(done=done, skipped=skipped, failed=failed, stale=stale + old, out=out, folder=root,
                    jpeg=f'{root}/iCloud/JPEG')


SYNC_CMD = env('PS_SYNC', os.path.expanduser(CONFIG.get('sync_command', '')))
SYNC_LOG = env('PS_SYNCLOG', os.path.expanduser(CONFIG.get('sync_log', '')))


def vanished():
    """Files moved to the Trash since the last good sync."""
    return room_()[1]


def delete_room():
    """How many files can go now. A sync tool can stop when too many vanish between two runs (3% here), so stay below."""
    return room_()[0]


def room_():
    if not SYNC_LOG:
        return 10 ** 9, 0
    total = sum(len(fs) for r, _, fs in os.walk(os.path.dirname(LIB)) if '/.git' not in r)
    begun = synced = ''
    try:
        with open(SYNC_LOG) as f:
            for l in f:
                m = re.match(r'(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (start\s*$|finished OK)', l)
                if m and m[2] != 'finished OK':
                    begun = m[1]
                elif m:
                    synced = begun
                elif ' start ' in l:
                    begun = synced                # a trial run or a resync does not count
    except FileNotFoundError:
        pass
    n = sum(t['n'] for t in load('trash.json', []) if t['at'] >= synced)
    return int(total * 0.025) - n, n


def files_of(b, marked):
    """Every file in the shoot that belongs to the marked photos: id -> paths."""
    root, ids = f"{LIB}/{b['name']}", {i['id'] for i in marked}
    kept = {p for i in b['items'] if i['id'] not in ids for p in i['raws']}      # a RAW that another photo still needs
    paths = [os.path.join(r, f) for r, ds, fs in os.walk(root) for f in fs if not f.startswith('.')]
    ext = lambda p: os.path.splitext(p)[1].lower()
    full = [p for p in paths if os.path.getsize(p)]
    sums = info([p for p in full if ext(p) in JPG | VID])
    res = {i['id']: {i['path']} | {p for p in i['raws'] if p not in kept} for i in marked}
    for p, m in sums.items():
        if m['md5'] in ids:
            res[m['md5']].add(p)
    for i in marked:                                          # exact copies of the RAW, also in Favorites and iCloud
        for q in [p for p in res[i['id']] if ext(p) in RAW]:
            same = [p for p in full if ext(p) in RAW and p not in kept and p != q and os.path.getsize(p) == os.path.getsize(q)
                    and quick(p) == quick(q)]
            res[i['id']] |= {p for p in same if md5(p) == md5(q)}
    for rel, (k, h, size) in load('divided.json', {}).get(b['name'], {}).items():
        p = f'{root}/{rel}'
        if k in ids and os.path.isfile(p) and os.path.getsize(p) == size and p not in kept:
            res[k].add(p)
    for l in res.values():                                    # darktable's edits of those files
        for p in list(l):
            s, e = os.path.splitext(p)
            for q in paths:
                if q == p + '.xmp' or re.fullmatch(re.escape(s) + r'_\d\d' + re.escape(e) + r'\.xmp', q) and not os.path.exists(q[:-4]):
                    l.add(q)
    return res


work = {'state': 'idle'}            # the Divide or Delete that is running, for the progress bar
work_stop = threading.Event()


def start_work(what, name):
    with lock:
        if work['state'] == 'running':
            raise RuntimeError('Something else is still running. Wait until it is done.')
        if name not in folders():
            raise RuntimeError('That folder is not there any more.')
        work_stop.clear()
        work.clear()
        work.update(state='running', what=what, name=name, step='', done=0, total=0, result=None, error=None)

    def run():
        try:
            work['result'] = {'divide': divide, 'delete': delete_marked}[what](name)
        except Exception as e:
            print(what, repr(e), file=sys.stderr)
            work['error'] = str(e)
        work['state'] = 'done'
    now = dict(work)
    threading.Thread(target=run, daemon=True).start()
    return now


def sync_now():
    """Run the sync, so its count of vanished files starts again. True once it has caught up with what was deleted."""
    room = delete_room()
    time.sleep(1.1)                                           # the log only has whole seconds
    while not work_stop.is_set():
        p = subprocess.Popen([SYNC_CMD], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while p.poll() is None:
            if work_stop.wait(0.3):
                return False                                  # the sync itself carries on
        if p.returncode:
            return False
        if delete_room() > room or not vanished():
            return True
        work_stop.wait(10)                                    # the hourly sync was already running: wait for it
    return False


def delete_marked(name):
    """Everything marked now goes to the Trash, in parts small enough for the sync, with a sync in between."""
    with divide_lock:
        b = scan(name)
        ids = {i['id'] for i in b['items'] if choices.get(i['id'], {}).get('x')}
        gone, n, failed, bad, why, stuck = [], 0, [], set(), '', 0
        while not work_stop.is_set():
            marked = [i for i in b['items'] if i['id'] in ids - bad and choices.get(i['id'], {}).get('x')]
            work.update(step='deleting', done=len(gone), total=len(gone) + len(bad) + len(marked))
            room, later, before = delete_room(), 0, len(gone)
            for i_id, l in files_of(b, marked).items():
                if work_stop.is_set():
                    break
                if not choices.get(i_id, {}).get('x'):        # changed his mind while this was running
                    continue
                l = sorted(p for p in l if os.path.isfile(p))
                if len(l) > room:
                    later += 1
                    continue
                binned = load('deleted.json', [])             # so the card import does not bring them back
                binned += [[os.path.getsize(p), quick(p).hex(), os.path.basename(p)] for p in l if not p.endswith('.xmp')]
                save(f'{DATA}/deleted.json', binned)
                r = subprocess.run(['gio', 'trash', '--', *l], capture_output=True, text=True)
                left = [p for p in l if os.path.exists(p)]
                n += len(l) - len(left)
                room -= len(l) - len(left)
                save(f'{DATA}/trash.json', load('trash.json', [])[-500:] + [dict(
                    at=datetime.now().isoformat(' ', 'seconds'), n=len(l) - len(left), files=[os.path.relpath(p, LIB) for p in l if p not in left])])
                if left:
                    print('trash', r.stderr, file=sys.stderr)
                    failed += [os.path.basename(p) for p in left]
                    bad.add(i_id)
                    continue
                gone.append(i_id)
                work['done'] = len(gone)
                with lock:
                    choices.pop(i_id, None)
                    save(f'{DATA}/choices.json', choices)
            if not later or work_stop.is_set():
                break
            stuck = 0 if len(gone) > before else stuck + 1
            if not SYNC_CMD or stuck > 1:
                why = 'wait'
                break
            work['step'] = 'syncing'
            if not sync_now():
                why = 'sync'
                break
            b = scan(name)
        b = scan(name)
        left = sum(i['id'] in ids and bool(choices.get(i['id'], {}).get('x')) for i in b['items']) - len(bad)
        return dict(gone=len(gone), files=n, failed=failed, left=left, why='stopped' if work_stop.is_set() else why)


def darktable():
    if env('PS_DARKTABLE'):
        return env('PS_DARKTABLE')
    ver = lambda f: [int(x) for x in re.findall(r'\d+', f)[:3]]
    try:
        apps = [f for f in os.listdir(f'{HOME}/AppImages') if f.lower().startswith('darktable') and f.endswith('.AppImage')]
    except FileNotFoundError:
        apps = []
    return f'{HOME}/AppImages/{max(apps, key=ver)}' if apps else shutil.which('darktable')


def edited_folder(name):
    """The folder in Edited with the same name as the shoot, made if it is not there."""
    if name not in folders():
        raise RuntimeError('That folder is not there any more.')
    os.makedirs(f'{EDITED}/{name}', exist_ok=True)
    return f'{EDITED}/{name}'


def finished(name, meta=None):
    """The favorites that already have a finished version somewhere in Edited: ids."""
    b = batches.get(name) or scan(name)
    fav = [i for i in b['items'] if choices.get(i['id'], {}).get('f') and i['kind'] != 'video']
    if not fav:
        return []
    if meta is None:
        meta = info(edited_files())
    at, same = {}, {}
    for p, m in meta.items():
        at.setdefault((m['cam'], m['dt']), []).append(os.path.splitext(os.path.basename(p))[0].lower())
    for i in b['items']:
        same[i['cam'], i['dt']] = same.get((i['cam'], i['dt']), 0) + 1
    here = {re.sub(r'_\d\d$', '', os.path.splitext(os.path.basename(p))[0].lower()) for p in meta
            if os.path.dirname(p) == f'{EDITED}/{name}'}
    res = []
    for i in fav:                                             # same name in the shoot's folder, or taken by the same camera in the same second
        stem, k = os.path.splitext(i['file'])[0].lower(), (i['cam'], i['dt'])
        if stem in here or any(same[k] == 1 or e.startswith(stem) for e in at.get(k, [])):
            res.append(i['id'])
    return res


def edited_files(top=None):
    return [os.path.join(r, f) for r, ds, fs in os.walk(top or EDITED) for f in fs
            if not f.startswith('.') and os.path.splitext(f)[1].lower() in ('.jpg', '.jpeg') and os.path.getsize(os.path.join(r, f))]


def to_edit():
    """Favorites from every shoot that have no finished version yet, newest shoot first."""
    meta, res = info(edited_files()), []
    for name in sorted({c['folder'] for c in list(choices.values()) if c.get('f')} & set(folders()), reverse=True):
        b = scan(name)
        made = set(finished(name, meta))
        l = [dict(id=i['id'], file=i['file'], dt=when(b, i)) for i in b['items']
             if choices.get(i['id'], {}).get('f') and i['kind'] != 'video' and i['id'] not in made]
        if l:
            res.append(dict(name=name, items=l, made=len(made)))
    return dict(shoots=res)


def darktable_open():
    for p in os.listdir('/proc'):
        if p.isdigit():
            try:
                with open(f'/proc/{p}/comm') as f:
                    if f.read().strip() == 'darktable':
                        return True
            except OSError:
                pass
    return False


def edit(name, only=None):
    b = scan(name)
    fav = [i for i in b['items'] if choices.get(i['id'], {}).get('f') and i['kind'] != 'video' and (only is None or i['id'] in only)]
    files = []
    for i in fav:                                            # the copy in Favorites if Divide made one
        p = (i['raws'] or [i['path']])[0]
        q = f"{LIB}/{name}/Favorites/{os.path.basename(p)}"
        files.append(q if os.path.exists(q) and os.path.getsize(q) == os.path.getsize(p) else p)
    app = darktable()
    if not app:
        raise RuntimeError('I could not find darktable on this laptop.')
    was_open = darktable_open()                              # then it keeps the export folder it already had
    if files:
        out = edited_folder(name)
        subprocess.Popen([app, *files, '--conf', f'plugins/imageio/storage/disk/file_directory={out}/$(FILE_NAME)'], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return dict(n=len(files), jpg=sum(not i['raws'] for i in fav), open=was_open)


# ---------- camera card ----------
CARD_JUNK = SIDE | {'.xml', '.cpi', '.mpl', '.bdm', '.ctg', '.dat', '.bnp', '.int', '.inp', '.bin', '.ind', '.db'}
card_lock = threading.Lock()      # one import at a time
card_meta, card_pics = {}, {}     # (path, size, mtime) -> [date, camera]; id -> path, for the little pictures
job = {'state': 'idle'}
job_stop = threading.Event()


def cards():
    """Cards that are in the laptop now: anything plugged in with a camera's folders on it."""
    if env('PS_CARDS'):
        spots = env('PS_CARDS').split(':')
    else:
        with open('/proc/mounts') as f:
            spots = [re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), l.split()[1]) for l in f]
        spots = [p for p in spots if p.startswith(('/media/', '/run/media/', '/mnt/'))]
    return [p for p in spots if any(os.path.isdir(f'{p}/{d}') for d in ('DCIM', 'PRIVATE/M4ROOT', 'PRIVATE/AVCHD'))]


def quick(path):
    """Tells two files of the same size apart without reading all of them."""
    h, n = hashlib.md5(), os.path.getsize(path)
    with open(path, 'rb') as f:
        h.update(f.read(1 << 16))
        f.seek(max(0, n - (1 << 16)))
        h.update(f.read(1 << 16))
    return h.digest()


def card_shift(cam, newest):
    """The correction this camera needed in its latest shoot, unless that would put the photos in the future."""
    past = sorted((n, c[cam]) for n, c in settings['shift'].items() if cam in c and re.match(r'\d{4}-\d\d-\d\d', n))
    h = past[-1][1] if past else 0
    return h if h and newest + timedelta(hours=h) < datetime.now() + timedelta(hours=12) else 0


def read_card(root, nofix=()):
    """Everything on the card as frames (a RAW and its JPG together), and what the library already has."""
    if root not in cards():
        raise RuntimeError('The card is not in the laptop any more.')
    frames, empty, other = {}, [], []
    for r, ds, fs in os.walk(root):
        ds[:] = sorted(d for d in ds if not d.startswith('.') and d not in ('THMBNL', 'System Volume Information'))
        for f in sorted(fs):
            p, (s, e) = os.path.join(r, f), os.path.splitext(f)
            e = e.lower()
            if f.startswith('.') or e in CARD_JUNK:
                continue
            if e not in JPG | RAW | VID:
                other.append(f)
                continue
            st = os.stat(p)
            if not st.st_size:
                empty.append(f)
                continue
            fr = frames.setdefault((r, s.lower()), dict(stem=s, files=[]))
            fr['files'].append(dict(path=p, name=f, ext=e, size=st.st_size, key=(p, st.st_size, st.st_mtime_ns), have=None))
    sizes = {}
    for r, ds, fs in os.walk(LIB):
        ds[:] = [d for d in ds if not d.startswith('.') and not (d in MINE and os.path.dirname(r) == LIB)]
        for f in fs:
            p = os.path.join(r, f)
            if os.path.splitext(f)[1].lower() in JPG | RAW | VID:
                sizes.setdefault(os.path.getsize(p), []).append(p)
    seen = {}
    binned = {(x[0], x[1]) for x in load('deleted.json', [])}
    was = {x[0] for x in binned}
    for fr in frames.values():
        for f in fr['files']:
            same = sizes.get(f['size'])
            if same:
                q = quick(f['path'])
                hit = [p for p in same if (seen.get(p) or seen.setdefault(p, quick(p))) == q]
                f['have'] = min(hit, key=lambda p: (p.count(os.sep), len(p)), default=None)
            f['bin'] = not f['have'] and f['size'] in was and (f['size'], quick(f['path']).hex()) in binned
        if any(f['bin'] for f in fr['files']) and not any(f['have'] for f in fr['files']):
            for f in fr['files']:                             # the other half of a deleted photo stays away too
                f['bin'] = True
        fr['new'] = [f for f in fr['files'] if not f['have'] and not f['bin']]
        fr['main'] = min(fr['files'], key=lambda f: (f['ext'] in VID, f['ext'] in RAW))
    todo = [fr['main'] for fr in frames.values() if fr['new'] and fr['main']['key'] not in card_meta]
    if todo:
        with tempfile.NamedTemporaryFile('w', suffix='.args') as a:
            a.write('\n'.join(f['path'] for f in todo))
            a.flush()
            out = subprocess.run(['exiftool', '-j', '-q', '-fast2', '-d', '%Y-%m-%dT%H:%M:%S', '-Model', '-DateTimeOriginal',
                                  '-CreateDate', '-@', a.name], capture_output=True, text=True).stdout
        meta = {m['SourceFile']: m for m in json.loads(out or '[]')}
        for f in todo:
            m = meta.get(f['path'], {})
            dt = str(m.get('DateTimeOriginal') or m.get('CreateDate') or '')
            try:
                datetime.fromisoformat(dt)
            except ValueError:
                dt = datetime.fromtimestamp(f['key'][2] / 1e9).isoformat(timespec='seconds')
            card_meta[f['key']] = [dt, str(m.get('Model', 'Unknown camera'))]
    cams = {}
    new = [fr for fr in frames.values() if fr['new']]
    for fr in new:
        fr['dt'], fr['cam'] = datetime.fromisoformat(card_meta[fr['main']['key']][0]), card_meta[fr['main']['key']][1]
        cams.setdefault(fr['cam'], []).append(fr)
    info_ = []
    for cam, l in sorted(cams.items()):
        a, z = min(x['dt'] for x in l), max(x['dt'] for x in l)
        h = card_shift(cam, z)
        use = 0 if cam in nofix else h
        for x in l:
            x['dt'] += timedelta(hours=use)
        info_.append(dict(cam=cam, hours=h, used=bool(use), first=a.isoformat(), last=z.isoformat(),
                          odd=z > datetime.now() + timedelta(hours=26) or a.year < 2015))
    for fr in new:                    # the other half of a photo that is already in the library goes next to it
        got = next((f['have'] for f in fr['files'] if f['have']), None)
        fr['beside'] = got
        fr['day'] = None if got else f"{fr['dt']:%Y-%m-%d}"
    # A RAW without its JPG is only worth a warning when the camera normally makes both.
    pics = [fr for fr in frames.values() if fr['main']['ext'] not in VID]
    kinds = lambda fr: {f['ext'] in RAW for f in fr['files']}
    both = sum(len(kinds(fr)) == 2 for fr in pics)
    alone = [fr['main']['name'] for fr in pics if len(kinds(fr)) == 1] if both * 2 > len(pics) else []
    return dict(root=root, frames=list(frames.values()), new=new, cams=info_, empty=empty, other=other, alone=alone)


def card_view(root, nofix=()):
    c = read_card(root, nofix)
    days = {}
    for fr in sorted(c['new'], key=lambda x: (x['dt'], x['stem'])):
        days.setdefault(fr['day'], []).append(fr)
    out = []
    for d, l in days.items():
        show = l[::max(1, len(l) // 6)][:6]
        ids = []
        for fr in show:
            k = hashlib.md5(repr(fr['main']['key']).encode()).hexdigest()
            card_pics[k] = fr['main']['path']
            ids.append(k)
        out.append(dict(day=d, photos=sum(x['main']['ext'] not in VID for x in l), videos=sum(x['main']['ext'] in VID for x in l),
                        files=sum(len(x['new']) for x in l), bytes=sum(f['size'] for x in l for f in x['new']), pics=ids,
                        into=sorted({os.path.relpath(x['beside'], LIB).split(os.sep)[0] for x in l if x['beside']})))
    files = [f for fr in c['frames'] for f in fr['files']]
    return dict(root=root, label=os.path.basename(root), days=out, cams=c['cams'], empty=c['empty'], other=c['other'],
                alone=c['alone'], files=len(files), have=sum(bool(f['have']) for f in files), binned=sum(f['bin'] for f in files), folders=folders())


def card_pic(k):
    p = card_pics[k]
    if os.path.splitext(p)[1].lower() in VID:
        return subprocess.run(['ffmpeg', '-v', 'error', '-i', p, '-frames:v', '1', '-vf', 'scale=400:-2', '-f', 'mjpeg', '-'],
                              capture_output=True).stdout
    import io
    im = Image.open(io.BytesIO(embedded(dict(path=p, file=p))) if os.path.splitext(p)[1].lower() in RAW else p)
    im.draft('RGB', (400, 400))
    im = ImageOps.exif_transpose(im).convert('RGB')
    im.thumbnail((400, 400))
    b = io.BytesIO()
    im.save(b, 'JPEG', quality=80)
    return b.getvalue()


def broken(path):
    """True when the file is cut off or cannot be read as a picture or video."""
    e = os.path.splitext(path)[1].lower()
    try:
        if e in JPG:
            with Image.open(path) as im:
                im.load()
        elif e in RAW:
            r = subprocess.run(['exiftool', '-n', '-j', '-a', '-G1', '-StripOffsets', '-StripByteCounts', path],
                               capture_output=True, text=True)
            m = json.loads(r.stdout)[0]
            for k, v in m.items():
                n = m.get(k.replace('StripOffsets', 'StripByteCounts'))
                if k.endswith('StripOffsets') and isinstance(v, int) and isinstance(n, int) and v + n > os.path.getsize(path):
                    return True
            embedded(dict(path=path, file=path))
        else:
            r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', path],
                               capture_output=True, text=True)
            return r.returncode != 0 or not r.stdout.strip()
    except Exception:
        return True
    return False


def shoot_name(date, name):
    name = re.sub(r'\s+', ' ', name).strip().rstrip('.')
    if not re.fullmatch(r'\d{4}-\d\d-\d\d', date):
        raise RuntimeError('Choose a date for the shoot.')
    datetime.fromisoformat(date)
    if not name:
        raise RuntimeError('Give the shoot a name first.')
    if re.search(r'["*:<>?/\\|\x00-\x1f]', name) or len(name) > 120:
        raise RuntimeError('Cloud drives do not allow these in a name: " * : < > ? / \\ |')
    full = f'{date} {name}'
    return next((f for f in folders() if f.lower() == full.lower()), full)     # cloud drives ignore capitals


def fresh_md5(path):
    """Checksum read from the disk itself, not from memory."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    finally:
        os.close(fd)
    return md5(path)


def copy_in(f, dst):
    """Copy one file from the card and compare. Built in the cache folder, so a sync tool never sees half a file."""
    tmp = f'{CACHE}/card-import.tmp'
    h = hashlib.md5()
    try:
        with open(f['path'], 'rb') as a, open(tmp, 'wb') as b:
            while part := a.read(1 << 20):
                h.update(part)
                b.write(part)
                job['bytes'] += len(part)
            b.flush()
            os.fsync(b.fileno())
        if os.path.getsize(tmp) != f['size'] or fresh_md5(tmp) != h.hexdigest():
            raise RuntimeError('the copy does not match the card')
        os.utime(tmp, ns=(f['key'][2], f['key'][2]))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.exists(dst):
            raise RuntimeError('a file with that name appeared meanwhile')
        shutil.move(tmp, dst)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def import_card(d):
    c = read_card(d['root'], d.get('nofix', ()))
    days = set(d.get('days', ()))
    pick = [fr for fr in c['new'] if (d.get('beside') if fr['beside'] else fr['day'] in days)]
    folder = shoot_name(d.get('date', ''), d.get('name', '')) if any(not fr['beside'] for fr in pick) else None
    chosen = {id(fr) for fr in pick}
    old = [f for fr in c['frames'] for f in fr['files'] if f['have']]
    need = sum(f['size'] for fr in pick for f in fr['new'])
    if need > shutil.disk_usage(LIB).free - 5e9:
        raise RuntimeError('There is not enough free space on the laptop for this card.')
    job.update(state='copying', bytes=0, total=need, file='', folder=folder, result=None, error=None)
    copied, failed, checks, stopped = [], [], [], False
    with ThreadPoolExecutor(3) as ex:
        for fr in pick:
            if fr['beside']:
                where, stem = os.path.dirname(fr['beside']), os.path.splitext(os.path.basename(fr['beside']))[0]
            else:
                where, stem = f'{LIB}/{folder}', fr['stem']
            if fr['beside']:
                there = {x.lower() for x in os.listdir(where)}
            else:                                             # anywhere in the shoot, whatever the ending
                there = {os.path.splitext(x)[0].lower() for r, _, fs in os.walk(where) for x in fs}
            # Two different photos can share a name, so the RAW and JPG get the same new one.
            n, s = 1, stem
            while any((s + os.path.splitext(f['name'])[1]).lower() in there for f in fr['new']) if fr['beside'] else s.lower() in there:
                n += 1
                s = f'{stem}_{n}'
            for f in fr['new']:
                if job_stop.is_set():
                    stopped = True
                    break
                job['file'] = f['name']
                start, dst = job['bytes'], f"{where}/{s}{os.path.splitext(f['name'])[1]}"
                try:
                    copy_in(f, dst)
                    f['done'] = dst
                    copied.append(f)
                    checks.append((f['name'], ex.submit(broken, dst)))
                except Exception as e:
                    print('import', f['name'], repr(e), file=sys.stderr)
                    if d['root'] not in cards():
                        raise RuntimeError(f'The card came out. {len(copied)} files were copied and checked. '
                                           'Put it back and import again to get the rest.')
                    failed.append(f['name'])
                job['bytes'] = start + f['size']
            if stopped:
                break
        if folder and copied:
            with lock:                        # remember the clock correction, for the dates that iCloud gets
                own = settings['shift'].setdefault(folder, {})
                first = min((fr['day'] for fr in pick if fr['day']), default='')
                if d.get('date') == first:
                    for cam in c['cams']:
                        if any(fr['cam'] == cam['cam'] and fr['day'] for fr in pick):
                            own.setdefault(cam['cam'], cam['hours'] if cam['used'] else 0)
                if not own:
                    del settings['shift'][folder]
                save(f'{DATA}/settings.json', settings)
        # Photos that were already here are compared in full too, or the card could not be called safe to format.
        job.update(state='checking', bytes=0, total=sum(f['size'] for f in old))
        for f in old:
            if stopped or job_stop.is_set():
                stopped = True
                break
            job['file'] = f['name']
            try:
                if md5(f['path']) != info([f['have']])[f['have']]['md5']:
                    failed.append(f['name'])
                else:
                    checks.append((f['name'], ex.submit(broken, f['have'])))
            except OSError:
                if d['root'] not in cards():
                    raise RuntimeError(f'The card came out before everything was checked. {len(copied)} files were copied. '
                                       'Put it back and import again to finish.')
                failed.append(f['name'])
            job['bytes'] += f['size']
        damaged = [n for n, x in checks if x.result()]
    left = 0 if stopped else sum(len(fr['new']) for fr in c['new'] if id(fr) not in chosen)
    gone = [f['name'] for f in copied + old if not os.path.exists(f.get('done') or f['have'])]
    failed += gone
    job['result'] = dict(folder=folder, copied=len(copied), photos=len({id(fr) for fr in pick if any('done' in f for f in fr['new'])}),
                         had=len(old), binned=sum(f['bin'] for fr in c['frames'] for f in fr['files']), failed=failed, damaged=damaged, left=left, empty=c['empty'], other=c['other'],
                         alone=c['alone'], stopped=stopped, safe=not (stopped or failed or left))
    with open(f'{DATA}/imports.log', 'a') as h:
        h.write(json.dumps(dict(at=datetime.now().isoformat(timespec='seconds'), **job['result'])) + '\n')


def start_import(d):
    if d['root'] not in cards():
        raise RuntimeError('The card is not in the laptop any more.')
    if d.get('days'):
        shoot_name(d.get('date', ''), d.get('name', ''))     # complain about the name before starting
    if not card_lock.acquire(blocking=False):
        raise RuntimeError('An import is already running.')
    job_stop.clear()
    job.update(state='reading', bytes=0, total=0, file='', result=None, error=None)

    def go():
        try:
            import_card(d)
            job['state'] = 'done'
        except Exception as e:
            print('import', repr(e), file=sys.stderr)
            job.update(state='done', error=str(e))
        finally:
            card_lock.release()
    threading.Thread(target=go, daemon=True).start()
    return job


# ---------- web server ----------
class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def send(self, body, ctype='application/json', code=200, head=()):
        if not isinstance(body, bytes):
            body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in dict({'Cache-Control': 'no-store'}, **dict(head)).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def allowed(self):
        """Only this laptop can connect. The Host check stops other websites reaching in through the browser."""
        global last_seen
        last_seen = time.time()
        if self.headers.get('Host', '') in (f'127.0.0.1:{PORT}', f'localhost:{PORT}'):
            return True
        self.send({'error': 'wrong address'}, code=403)
        return False

    def do_GET(self):
        if not self.allowed():
            return
        u = urlparse(self.path)
        try:
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == '/':
                with open(f'{HERE}/index.html') as f:
                    page = f.read()
                cfg = dict(root=os.path.basename(ROOT), cloud=CLOUD, address=CONFIG.get('address', ''))
                page = page.replace('{{CONFIG}}', json.dumps(cfg).replace('<', '\\u003c'))
                return self.send(page, 'text/html; charset=utf-8')
            if u.path == '/api/folders':
                return self.send(dict(folders=overview(), last=place.get('last')))
            if u.path == '/api/batch':
                b = scan(q['name'])
                threading.Thread(target=warm, args=(b,), daemon=True).start()
                return self.send(view(b))
            if u.path == '/api/stacks':
                return self.send(dict(stacks=stacks(q['name'])))
            if u.path == '/api/settings':
                return self.send(shot_settings(items.get(q['id']) or finals[q['id']]))
            if u.path == '/api/toedit':
                return self.send(to_edit())
            if u.path == '/api/web':
                return self.send(web_view())
            if u.path == '/api/exported':
                return self.send(dict(ids=finished(q['name'])))
            if u.path == '/api/divided':
                return self.send(divided(q['name']))
            if u.path == '/api/work':
                return self.send(work)
            if u.path == '/api/cards':
                return self.send(dict(cards=cards(), job=job))
            if u.path == '/api/card':
                return self.send(card_view(q['root'], json.loads(q.get('nofix', '[]'))))
            if u.path.startswith('/card/') and u.path[6:] in card_pics:
                return self.send(card_pic(u.path[6:]), 'image/jpeg')
            if u.path == '/api/edited':
                return self.send(edited())
            if u.path.startswith(('/site/', '/preview/')):    # the website as it is on this laptop; preview stays inside the app
                p = os.path.realpath(f"{SITE}/{unquote(u.path.split('/', 2)[2]) or 'index.html'}")
                if p.startswith(os.path.realpath(SITE) + os.sep) and '/.' not in p[len(os.path.realpath(SITE)):] and os.path.isfile(p):
                    return self.file(p)
            m = re.fullmatch(r'/(thumb|big|full|play)/([0-9a-f]{32})', u.path)
            if m and (m[2] in items or m[2] in finals):
                it = items.get(m[2]) or finals[m[2]]
                if m[1] == 'play':
                    return self.file(playable(it), cache=True)
                if m[1] == 'full' and it['kind'] != 'raw':
                    return self.file(it['path'])
                if m[1] == 'full':                             # turned the right way up, like the previews
                    return self.file(preview(it, 9999), cache=True)
                return self.file(preview(it, 700 if m[1] == 'thumb' else 2000), cache=True)
            self.send({'error': 'not found'}, code=404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except KeyError:
            self.send({'error': 'That folder is not there any more.'}, code=404)
        except Exception as e:
            print(u.path, repr(e), file=sys.stderr)
            self.send({'error': str(e)}, code=500)

    def file(self, path, cache=False):
        ctype = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.html': 'text/html; charset=utf-8', '.css': 'text/css',
                 '.js': 'text/javascript', '.mov': 'video/mp4',
                 '.mp4': 'video/mp4', '.m4v': 'video/mp4'}.get(os.path.splitext(path)[1].lower(), 'application/octet-stream')
        size = os.path.getsize(path)
        a, z, code = 0, size - 1, 200
        m = re.fullmatch(r'bytes=(\d*)-(\d*)', self.headers.get('Range', ''))
        if m and (m[1] or m[2]):
            if m[1]:
                a, z = int(m[1]), min(int(m[2] or z), z)
            else:
                a = max(0, size - int(m[2]))
            code = 206
            if a > z:
                return self.send('', code=416, head={'Content-Range': f'bytes */{size}'})
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(z - a + 1))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', 'private, max-age=604800' if cache else 'no-cache')
        if code == 206:
            self.send_header('Content-Range', f'bytes {a}-{z}/{size}')
        self.end_headers()
        with open(path, 'rb') as f:
            f.seek(a)
            left = z - a + 1
            while left and (chunk := f.read(min(left, 1 << 18))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_POST(self):
        if not self.allowed():
            return
        try:
            n = int(self.headers.get('Content-Length', 0))
            if n > 5_000_000 or self.headers.get('Content-Type') != 'application/json':
                self.close_connection = True
                return self.send({'error': 'bad request'}, code=400)
            d = json.loads(self.rfile.read(n) or '{}')
            self.send(self.post(d))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print(self.path, repr(e), file=sys.stderr)
            self.send({'error': str(e)}, code=500)

    def post(self, d):
        if self.path == '/api/choose':
            now = datetime.now().isoformat(timespec='seconds')
            with lock:
                for k, c in d['set'].items():
                    if not ID.fullmatch(k) or k not in items:
                        continue
                    new = {x: bool(c.get(x)) for x in 'finx'}
                    if any(new.values()):
                        choices[k] = dict(new, file=items[k]['file'], folder=items[k]['folder'])
                    else:
                        choices.pop(k, None)
                    with open(f'{DATA}/history.log', 'a') as h:
                        h.write(json.dumps(dict(at=now, id=k, file=items[k]['file'], folder=items[k]['folder'], **new)) + '\n')
                save(f'{DATA}/choices.json', choices)
            return {}
        if self.path == '/api/at':                            # to carry on from the same photo another day
            if d['name'] in folders() and ID.fullmatch(d['id']):
                with lock:
                    place['last'] = d['name']
                    place.setdefault('at', {})[d['name']] = d['id']
                    save(f'{DATA}/place.json', place)
            return {}
        if self.path == '/api/shift':
            h = float(d['hours'])
            if not abs(h) < 24 * 36500 or d['name'] not in folders():
                raise ValueError('That is not a valid correction.')
            with lock:
                settings['shift'].setdefault(d['name'], {})[str(d['cam'])] = h
                save(f'{DATA}/settings.json', settings)
            return view(scan(d['name']))
        if self.path == '/api/site/choose':
            with site_lock:
                st = site_state()
                k = d['id']
                if k in finals and ID.fullmatch(k):
                    what = 'drops' if d.get('remove') else 'picks'
                    st[what] = [p for p in st[what] if p != k] + ([k] if d['on'] else [])
                    save(f'{DATA}/site.json', st)
            return {}
        if self.path in ('/api/site/prepare', '/api/site/undo', '/api/site/publish'):
            return {'prepare': site_prepare, 'undo': site_undo, 'publish': site_publish}[self.path[10:]]()
        if self.path == '/api/web/save':
            return web_save(d.get('order') or [], d.get('captions') or {})
        if self.path == '/api/web/collections':
            return web_collections(d['collections'])
        if self.path == '/api/web/reset':
            return web_reset()
        if self.path == '/api/divide':
            return start_work('divide', d['name'])
        if self.path == '/api/card/import':
            return start_import(d)
        if self.path == '/api/card/stop':
            job_stop.set()
            return {}
        if self.path == '/api/delete':
            return start_work('delete', d['name'])
        if self.path == '/api/work/stop':
            work_stop.set()
            return {}
        if self.path == '/api/ping':
            return {'closing': closing.is_set()}
        if self.path == '/api/edit':
            return edit(d['name'], d.get('ids'))
        if self.path == '/api/open':
            p = f"{LIB}/{d['name']}"
            if d['name'] in folders() and os.path.isdir(p):
                subprocess.Popen(['xdg-open', p], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {}
        raise RuntimeError('unknown request')


def overview():
    res = []
    for n in folders():
        b = batches.get(n)
        r = dict(name=n, ready=bool(b))
        if b:
            cs = [choices.get(i['id'], {}) for i in b['items']]
            r.update(total=len(cs), done=sum(bool(c) for c in cs), f=sum(c.get('f', False) for c in cs),
                     i=sum(c.get('i', False) for c in cs), covers=[i['id'] for i in b['items'][::max(1, len(cs) // 3)][:3]],
                     last=max((when(b, i) for i in b['items']), default=''))
        m = re.match(r'\d{4}-\d\d-\d\d', n)
        r['key'] = m[0] if m else (min((when(b, i) for i in b['items']), default='') if b else '9999')
        res.append(r)
    return sorted(res, key=lambda r: r['key'], reverse=True)


closing = threading.Event()        # the window is shut, the last job is finishing


def wait_for_old():
    """Opened again while the last job of the closed window is still finishing: wait for it, then start afresh."""
    import urllib.error, urllib.request
    told = False
    while True:
        try:
            r = urllib.request.Request(f'http://127.0.0.1:{PORT}/api/ping', b'{}', {'Content-Type': 'application/json'})
            with urllib.request.urlopen(r, timeout=5) as a:
                if not json.load(a).get('closing'):
                    return                                    # it is open: its window comes forward
        except (urllib.error.HTTPError, ValueError):
            return
        except OSError:
            os.execv(sys.executable, [sys.executable, os.path.abspath(__file__), *sys.argv[1:]])
        if not told:
            subprocess.Popen(['notify-send', 'Photo sorter', 'Finishing the last job. It opens by itself in a moment.'])
            told = True
        time.sleep(0.5)


def index_all():
    for n in sorted(folders(), reverse=True):
        try:
            if n not in batches:
                scan(n)
        except Exception as e:
            print('scan', n, repr(e), file=sys.stderr)
    indexed.set()


def idle_quit(srv):
    """Close by itself half an hour after the last request."""
    while time.time() - last_seen < 1800:
        time.sleep(30)
    srv.shutdown()


def window(url, done):
    """The app's own window (GTK and WebKit, both part of Ubuntu)."""
    # Without this the window crashes on some NVIDIA drivers ("Could not create GBM EGL display").
    os.environ.setdefault('WEBKIT_DISABLE_DMABUF_RENDERER', '1')
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('WebKit2', '4.0')
    from gi.repository import Gio, GLib, Gtk, WebKit2
    GLib.set_prgname('photo-sorter')           # ties the window to its icon in the dock
    GLib.set_application_name('Photo sorter')
    app = Gtk.Application(application_id='local.photosorter.App', flags=Gio.ApplicationFlags.NON_UNIQUE
                          if env('PS_PORT') else Gio.ApplicationFlags.FLAGS_NONE)

    def policy(view, d, kind):
        """Links to other sites, such as iCloud Photos, open in the normal browser."""
        if kind == WebKit2.PolicyDecisionType.RESPONSE:
            return False
        uri = d.get_navigation_action().get_request().get_uri()
        if uri.startswith(url) and not uri.startswith(url + 'site/') or uri.startswith('about:'):
            return False
        d.ignore()
        if uri.startswith(('https://', url)):
            Gio.AppInfo.launch_default_for_uri(uri, None)
        return True

    def activate(app):
        if app.get_windows():                  # icon pressed again: bring the window forward
            return app.get_windows()[0].present()
        win = Gtk.ApplicationWindow(application=app, title='Photo sorter')
        win.set_default_size(1280, 860)
        win.maximize()
        win.set_icon_from_file(f'{HERE}/icon.png')
        view = WebKit2.WebView()
        talk = view.get_user_content_manager()                 # the page asks for the whole screen for one photo
        talk.register_script_message_handler('full')
        talk.connect('script-message-received::full', lambda m, r: win.fullscreen() if r.get_js_value().to_boolean() else win.unfullscreen())
        view.get_context().set_preferred_languages(['en-GB'])   # day/month/year and 24 hours in the date fields
        view.connect('decide-policy', policy)
        view.connect('context-menu', lambda *a: True)
        view.connect('notify::title', lambda v, _: win.set_title(v.get_title() or 'Photo sorter'))
        view.connect('web-process-terminated', lambda v, _: v.reload())
        view.load_uri(url)
        win.add(view)
        win.show_all()
        win.present()
    app.connect('activate', activate)
    app.run([])
    done()


def main():
    ap = argparse.ArgumentParser(description='Sort a shoot into Favorites and iCloud memories.')
    ap.add_argument('--no-window', '--no-browser', dest='bare', action='store_true', help='only the server, no window')
    a = ap.parse_args()
    url = f'http://127.0.0.1:{PORT}/'
    try:
        srv = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
        srv.daemon_threads = True
        threading.Thread(target=index_all, daemon=True).start()
    except OSError:                       # already running: a second start only shows the window
        srv = None
        wait_for_old()
    if a.bare:
        if srv:
            threading.Thread(target=idle_quit, args=(srv,), daemon=True).start()
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
        return
    if srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    # closing the window lets a running Divide or website step finish first; an import stops after the current file, a
    # Delete after the current photo
    window(url, lambda: (closing.set(), job_stop.set(), work_stop.set(), divide_lock.acquire(), site_lock.acquire(), card_lock.acquire()))


if __name__ == '__main__':
    main()
