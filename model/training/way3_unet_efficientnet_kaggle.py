# %% [markdown]
# # Acne Care AI — Way 3: U-Net + EfficientNetV2-S (no YOLO) · Kaggle or Google Colab · TensorFlow / Keras
#
# **Google Colab:** Runtime → Change runtime type → **T4 GPU**. 🔑 Secrets (left panel) → `ROBOFLOW_API_KEY`
# with **Notebook access ON**. `split_manifest_v2.json` is read from `MyDrive/acne_phase1/`, results go to
# `MyDrive/acne_way3/`. If Colab disconnects, just **Run all** again: training continues from the last epoch.
#
# **One model, three answers for every face photo:**
# 1. **Spot map** — colours every acne pixel, so every spot is **found** and **counted** (like AcneAI, MICCAI 2024).
# 2. **Type map** — says which of the 5 types each spot is: Blackheads, Cyst, Papules, Pustules, Whiteheads.
# 3. **Type share** — the % of each type for the whole face, with **0 %** for absent types (the Way 2 idea,
#    label distribution learning, Wu et al. ICCV 2019).
#
# The encoder (the part that "looks" at the image) is **EfficientNetV2-S** pretrained on ImageNet and fine-tuned.
# The decoder is a **U-Net**. Training several outputs together (multi-task learning) usually helps all of them.
#
# **Maximum data:** your 3 datasets + extra Roboflow acne datasets that have type labels.
# Extra datasets go **only into training**, and any photo that looks like a val/test photo is removed,
# so the test is still the **same 114 photos** as Way 1, Way 1 v2 and Way 2 (fair comparison).
#
# ### Kaggle setup (once)
# 1. **Settings → Accelerator → GPU T4 x2**, **Internet → On**.
# 2. **Add-ons → Secrets** → tick `ROBOFLOW_API_KEY` for this notebook.
# 3. **+ Add Input** → your dataset with `split_manifest_v2.json` (from Google Drive `MyDrive/acne_phase1/`)
#    — keeps the same test photos as before. *(optional, strongly recommended)*
# 4. *(optional)* a dataset with your own face photos, for the last step.
# 5. **Add-ons → Secrets**: also add and tick `KAGGLE_USERNAME` and `KAGGLE_KEY` (Kaggle → Settings → API →
#    Create New Token → open kaggle.json). Then a checkpoint is saved to a **private Kaggle Dataset** after every
#    epoch (~30 min) and, after any stop/restart, **Run All** continues from the last saved epoch.
# 6. **Save Version → Save & Run All (Commit)** is still the safest (keeps running if you close the browser).
#    Download `way3_results.zip` from Output.

# %%
# 0) GPU check + installs (TensorFlow is already installed on Kaggle)
!nvidia-smi --query-gpu=name,memory.total --format=csv
%pip install -q roboflow imagehash kaggle

# %%
# 1) Config
import os, json, math, random, shutil, glob, time, zipfile
from pathlib import Path
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import yaml
import cv2
from PIL import Image

import sys
IN_COLAB = 'google.colab' in sys.modules
if IN_COLAB:                                 # Google Colab: keep results on Google Drive (survives disconnects)
    from google.colab import drive
    drive.mount('/content/drive')
    OUT  = Path('/content/drive/MyDrive/acne_way3')
    WORK = Path('/content/acne_way3')
else:                                        # Kaggle
    OUT  = Path('/kaggle/working/way3')
    WORK = Path('/tmp/acne_way3')
RAW_DIR  = WORK / 'raw'
MASK_DIR = WORK / 'masks'
for p in (OUT, WORK, RAW_DIR, MASK_DIR):
    p.mkdir(parents=True, exist_ok=True)

SEED = 42
random.seed(SEED); np.random.seed(SEED)

# Core datasets = same as Way 1 / Way 2 (they make the train/val/test split)
CORE_DATASETS = [
    dict(name='ewu', workspace='east-west-university-dhaka-bangladesh', project='acne-detection-olqno',
         version=None, role='typed', required=True),
    dict(name='acne04', workspace='andrei-dore-5lz05', project='acne04',
         version=1, role='acne_only', required=True),
    dict(name='acne04_small', workspace='detection-used', project='acne04-lc88b',
         version=1, role='typed', required=False),
]
# Extra datasets (Roboflow Universe, acne types) -> TRAIN ONLY. Any that fail to download are skipped.
EXTRA_DATASETS = [
    dict(name='x_acne5',      workspace='rungroj',                 project='acne5',                version=None, role='typed', required=False),
    dict(name='x_skripsi',    workspace='skripsi-lwikn',           project='acne-hwtkb',           version=None, role='typed', required=False),
    dict(name='x_acnetypes',  workspace='sujal-gupta-u0zee',       project='acne_types_detection', version=None, role='typed', required=False),
    dict(name='x_acnerec2',   workspace='east-west-university-dhaka-bangladesh', project='acnerec2', version=None, role='typed', required=False),
    dict(name='x_widetech',   workspace='ai-widetech-2',           project='acne-detection-hrhbi', version=None, role='typed', required=False),
    dict(name='x_zukbx',      workspace='acne-detection-lhbzl',    project='acne-detection-zukbx', version=None, role='typed', required=False),
    dict(name='x_acnow',      workspace='acnow',                   project='acne04-rro3y',         version=None, role='typed', required=False),
]

TYPES    = ['Blackheads', 'Cyst', 'Papules', 'Pustules', 'Whiteheads']
NT       = len(TYPES)
SEVERITY = {'Blackheads': 'Mild', 'Whiteheads': 'Mild', 'Papules': 'Moderate', 'Pustules': 'Moderate', 'Cyst': 'Severe'}
VAL_FRAC, TEST_FRAC, PHASH_DIST = 0.15, 0.10, 5
GENERIC_ACNE = {'fore', 'acne', 'object', 'acne vulgaris', 'unlabeled', 'unlabelled', 'acnes', 'pimple', 'jerawat',
                'comedo', 'comedos', 'comedone', 'comedones'}   # comedo = blackhead OR whitehead -> spot, type unknown

# Model / training
import subprocess
N_GPU = max(1, subprocess.run(['nvidia-smi', '-L'], capture_output=True, text=True).stdout.count('GPU '))
IMG          = 640        # network input (tiles of the face are zoomed to this size)
BATCH        = 4 * N_GPU  # 4 photos per GPU. If "out of memory": 2 * N_GPU
EPOCHS       = 20         # 20 short epochs (the learning rate schedule ends exactly at the last one)
MAX_STEPS    = 2000       # steps per epoch -> one epoch ≈ 30–35 min on 2× T4 = a checkpoint every ~30 min
TRAIN_HOURS  = 11.0       # total training time budget, counted across restarts (may need 2 Kaggle sessions)
WARM_EPOCHS  = 3          # decoder-only epochs before unfreezing EfficientNet
LR_HEAD      = 1e-3
LR_ALL       = 1e-4
PATIENCE     = 10
W_SPOT, W_TYPE, W_SHARE = 1.0, 1.0, 0.5   # loss weights of the 3 outputs
ZOOM_MIN     = 0.40       # training crops cover 40–100 % of the photo (zoom-in = small spots look bigger)
POS_WEIGHT   = 3.0        # spot pixels are rare -> count them 3× in the loss

# Prediction
GRID_OPTIONS = [(1,), (1, 2)]               # zoom tiles tried on VAL
TILE_FRAC    = {1: 1.0, 2: 0.6}
THR_OPTIONS  = [0.3, 0.4, 0.5, 0.6]         # spot-pixel threshold tried on VAL
MIN_AREA     = 4                            # px (at 640 scale): smaller blobs are noise
MATCH_IOU    = 0.30

# Earlier results on the same test photos (for the final table)
EARLIER = {
    'Way 1 (YOLOv8m + EffNet)':   dict(pct_MAE=13.70, presence_acc=82.3, spots_found=None, found_named=None),
    'Way 1 v2 (YOLO11l + EffNet)': dict(pct_MAE=13.31, presence_acc=74.4, spots_found=52.1, found_named=42.3),
    'Way 2 (EffNet only)':        dict(pct_MAE=11.44, presence_acc=87.0, spots_found=None, found_named=None),
}

def find_input(name):
    roots = ['/content/drive/MyDrive/acne_phase1', '/content/drive/MyDrive'] if IN_COLAB else ['/kaggle/input']
    for root in roots:
        hits = sorted(glob.glob(f'{root}/**/{name}', recursive=True)) if root.endswith('input') else \
               sorted(glob.glob(f'{root}/{name}'))
        if hits:
            return Path(hits[0])
    return None
OLD_MANIFEST = find_input('split_manifest_v2.json')

# ---- Checkpoints that survive a Kaggle restart: saved to a PRIVATE Kaggle Dataset in your account ----
#  Needs 2 Kaggle Secrets (Add-ons → Secrets, tick both): KAGGLE_USERNAME and KAGGLE_KEY
#  (Kaggle → your profile → Settings → API → "Create New Token" downloads kaggle.json with both values).
#  On Colab, checkpoints go to Google Drive instead, so no secrets are needed there.
CKPT_SLUG = 'acne-way3-checkpoints'
CKPT_FILES = ['last.keras', 'way3_unet_effnetv2s.keras', 'train_state.json', 'TRAIN_DONE']
KAGGLE_SYNC = False
if not IN_COLAB:
    try:
        from kaggle_secrets import UserSecretsClient
        _sec = UserSecretsClient()
        os.environ['KAGGLE_USERNAME'] = _sec.get_secret('KAGGLE_USERNAME').strip()
        try:
            os.environ['KAGGLE_KEY'] = _sec.get_secret('KAGGLE_KEY').strip()            # legacy key (kaggle.json)
        except Exception:
            os.environ['KAGGLE_API_TOKEN'] = _sec.get_secret('KAGGLE_API_TOKEN').strip()  # new-style API token
        KAGGLE_SYNC = True
    except Exception as e:
        print('⚠️  KAGGLE_USERNAME / KAGGLE_KEY secrets not found -> checkpoints will NOT survive a restart.', str(e)[:120])
CKPT_ID = f"{os.environ.get('KAGGLE_USERNAME', '')}/{CKPT_SLUG}"

def _kaggle(*args, timeout=1200):
    r = subprocess.run(['kaggle', *args], capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()

def restore_checkpoint():
    """Download the last saved checkpoint (if any) into OUT, so training continues where it stopped."""
    if not KAGGLE_SYNC or (OUT / 'train_state.json').exists():
        return
    code, msg = _kaggle('datasets', 'download', '-d', CKPT_ID, '-p', str(OUT), '--unzip', '--force')
    if code == 0 and (OUT / 'train_state.json').exists():
        st = json.load(open(OUT / 'train_state.json'))
        print(f"✅ Checkpoint restored from Kaggle Dataset {CKPT_ID}: epoch {st['epoch'] + 1} done, {st['hours']:.2f} h")
    else:
        print('No saved checkpoint yet (first run) — training starts from the beginning.')

def backup_checkpoint(note):
    """Upload last + best model + state as a new version of the private checkpoint dataset (≈ 1–3 min)."""
    if not KAGGLE_SYNC:
        return
    stage = WORK / 'ckpt_upload'
    shutil.rmtree(stage, ignore_errors=True); stage.mkdir(parents=True)
    for f in CKPT_FILES:
        if (OUT / f).exists():
            shutil.copy2(OUT / f, stage / f)
    json.dump(dict(title=CKPT_SLUG, id=CKPT_ID, licenses=[dict(name='CC0-1.0')]), open(stage / 'dataset-metadata.json', 'w'))
    code, msg = _kaggle('datasets', 'version', '-p', str(stage), '-m', note, '-q')    # update existing dataset
    if code != 0:
        code, msg = _kaggle('datasets', 'create', '-p', str(stage), '-q')              # first time: create (private)
    print(f'    ☁️  checkpoint saved to Kaggle Dataset ({note})' if code == 0 else f'    ⚠️  checkpoint upload failed: {msg[-200:]}')

restore_checkpoint()
print('Running on', 'Google Colab' if IN_COLAB else 'Kaggle', f'| GPUs: {N_GPU} | batch {BATCH}',
      '| checkpoints:', 'Google Drive' if IN_COLAB else (f'Kaggle Dataset {CKPT_ID}' if KAGGLE_SYNC else 'NOT saved'))
print('Results folder:', OUT)
print('Same-split manifest:', OLD_MANIFEST)

# %%
# 2) Download datasets from Roboflow (key from Kaggle Secrets)
from roboflow import Roboflow
RF_KEY = None
try:
    if IN_COLAB:
        from google.colab import userdata
        RF_KEY = userdata.get('ROBOFLOW_API_KEY')
    else:
        from kaggle_secrets import UserSecretsClient
        RF_KEY = UserSecretsClient().get_secret('ROBOFLOW_API_KEY')
except Exception as e:
    print('Could not read the secret:', e)
RF_KEY = RF_KEY or os.environ.get('ROBOFLOW_API_KEY')
if not RF_KEY:
    raise RuntimeError('Add the secret ROBOFLOW_API_KEY: Colab = 🔑 Secrets panel (left) + "Notebook access" ON; '
                       'Kaggle = Add-ons → Secrets and tick it for this notebook.')
rf = Roboflow(api_key=RF_KEY)

def find_version(proj, project_id, max_probe=30):
    try:
        vs = [int(str(x.version).split('/')[-1]) for x in proj.versions()]
        if vs:
            return max(vs)
    except Exception:
        pass
    found, misses = None, 0
    for v in range(1, max_probe + 1):
        try:
            proj.version(v); found, misses = v, 0
        except Exception:
            misses += 1
            if found is not None and misses >= 5:
                break
    if found is None:
        raise RuntimeError(f'no downloadable version for "{project_id}"')
    return found

def download(ds):
    out = RAW_DIR / ds['name']
    if (out / 'data.yaml').exists():
        return out
    proj = rf.workspace(ds['workspace']).project(ds['project'])
    v = ds['version'] or find_version(proj, ds['project'])
    print(f"Downloading {ds['name']} v{v} ...")
    proj.version(v).download('yolov8', location=str(out), overwrite=True)
    if not (out / 'data.yaml').exists():
        raise RuntimeError('no data.yaml (not an object-detection dataset?)')
    return out

def download_all(lst):
    ok = []
    for ds in lst:
        try:
            download(ds); ok.append(ds)
        except Exception as e:
            if ds['required']:
                raise RuntimeError(f"Could not download required dataset {ds['name']}: {e}")
            print(f"⚠️  Skipping {ds['name']}: {str(e)[:150]}")
    return ok

ACTIVE = download_all(CORE_DATASETS)
EXTRA  = download_all(EXTRA_DATASETS)
print('Core:', [d['name'] for d in ACTIVE], '| Extra (train only):', [d['name'] for d in EXTRA])

# %%
# 3) Labels + the SAME leak-free split as before; extra datasets added to TRAIN only (val/test look-alikes removed)
import imagehash
import pandas as pd

IMG_EXT = {'.jpg', '.jpeg', '.png', '.bmp', '.webp'}

def map_type(name):
    n = str(name).strip().lower().replace('-', ' ').replace('_', ' ')
    if 'black' in n:  return 'Blackheads'
    if 'white' in n:  return 'Whiteheads'
    if 'comedo' in n and 'open' in n:   return 'Blackheads'   # open comedo = blackhead
    if 'comedo' in n and 'closed' in n: return 'Whiteheads'   # closed comedo = whitehead
    if 'papul' in n:  return 'Papules'
    if 'pustul' in n: return 'Pustules'
    if 'cyst' in n or 'nodul' in n: return 'Cyst'
    return None

def read_names(root):
    names = yaml.safe_load(open(root / 'data.yaml'))['names']
    if isinstance(names, dict):
        names = [names[k] for k in sorted(names, key=int)]
    return names

def parse_label(txt):
    out = []
    if not txt.exists():
        return out
    for line in txt.read_text().splitlines():
        p = line.split()
        if len(p) < 5:
            continue
        c, vals = int(float(p[0])), [float(v) for v in p[1:]]
        if len(vals) == 4:
            cx, cy, w, h = vals
        elif len(vals) % 2 == 0:
            xs, ys = vals[0::2], vals[1::2]
            cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
            w, h = max(xs) - min(xs), max(ys) - min(ys)
        else:
            continue
        if w > 0 and h > 0:
            out.append((c, cx, cy, w, h))
    return out

def image_info(path):
    try:
        with Image.open(path) as im:
            w, h = im.size
            ph = imagehash.phash(im.convert('L'))
        return w, h, int(str(ph), 16)
    except Exception:
        return 0, 0, 0

def popcount64(x):
    if hasattr(np, 'bitwise_count'):
        return np.bitwise_count(x)
    return np.unpackbits(x.view(np.uint8).reshape(*x.shape, 8), axis=-1).sum(-1)

def read_records(ds_list):
    records = []
    for ds in ds_list:
        root, names = RAW_DIR / ds['name'], read_names(RAW_DIR / ds['name'])
        print(f"{ds['name']:13s} classes: {names}")
        for img in sorted(root.rglob('*')):
            if img.suffix.lower() not in IMG_EXT or img.parent.name != 'images':
                continue
            boxes = []
            for c, cx, cy, w, h in parse_label(img.parent.parent / 'labels' / (img.stem + '.txt')):
                if ds['role'] == 'acne_only':
                    t = 'acne'
                else:
                    name = str(names[c]).strip().lower() if c < len(names) else ''
                    t = map_type(name) or ('acne' if name in GENERIC_ACNE else None)
                    if t is None:          # dark spot, scar, ... = not acne -> ignored
                        continue
                boxes.append([t, cx, cy, w, h])
            records.append(dict(path=str(img), source=ds['name'], role=ds['role'], boxes=boxes,
                                orig_split=img.parent.parent.name,
                                key=f"{ds['name']}::{img.stem.split('.rf.')[0]}"))
    return records

def add_info(records):
    with ThreadPoolExecutor(8) as ex:
        infos = list(ex.map(image_info, [r['path'] for r in records]))
    for r, (w, h, ph) in zip(records, infos):
        r['w'], r['h'], r['phash'] = w, h, ph
    return records

def build_manifest():
    records = add_info(read_records(ACTIVE))
    n = len(records); parent = list(range(n))
    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]; a = parent[a]
        return a
    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb: parent[rb] = ra
    first = {}
    for i, r in enumerate(records):
        if r['key'] in first: union(first[r['key']], i)
        else: first[r['key']] = i
    H = np.array([r['phash'] for r in records], dtype=np.uint64)
    for s in range(0, n, 512):
        d = popcount64(H[s:s + 512, None] ^ H[None, :])
        for a, b in zip(*np.nonzero(d <= PHASH_DIST)):
            a += s
            if a < b: union(a, b)
    groups = defaultdict(list)
    for i in range(n): groups[find(i)].append(i)
    type_freq = Counter(b[0] for r in records for b in r['boxes'] if b[0] in TYPES)
    def strat_key(idxs):
        present = {b[0] for i in idxs for b in records[i]['boxes'] if b[0] in TYPES}
        if present: return min(present, key=lambda t: type_freq[t])
        return 'acne_only' if any(records[i]['role'] == 'acne_only' for i in idxs) else 'none'
    rng = random.Random(SEED)
    by_key = defaultdict(list)
    for g in sorted(groups): by_key[strat_key(groups[g])].append(g)
    for k, gs in by_key.items():
        rng.shuffle(gs)
        nt, nv = round(len(gs) * TEST_FRAC), round(len(gs) * VAL_FRAC)
        for j, g in enumerate(gs):
            split = 'test' if j < nt else 'val' if j < nt + nv else 'train'
            idxs = sorted(groups[g])
            if split == 'train':
                keep = idxs
            else:
                clean = [i for i in idxs if records[i]['orig_split'] in ('valid', 'test')]
                keep = [(clean or idxs)[0]]
            for i in idxs:
                records[i]['split'] = split if i in keep else None
    return records

if OLD_MANIFEST:
    records = json.load(open(OLD_MANIFEST))
    for r in records:
        for old in ('/content/work/raw', '/kaggle/working/raw', '/tmp/acne_work/raw'):
            r['path'] = r['path'].replace(old, str(RAW_DIR))
    print('✅ Using the SAME split as Way 1 / Way 2:', OLD_MANIFEST)
    if 'phash' not in records[0]:
        records = add_info(records)
else:
    records = build_manifest()
    print('Rebuilt the split with the same code + seed as Way 1.')
for r in records:
    if r.get('split') and not os.path.exists(r['path']):
        r['split'] = None

# ---- extra datasets: train only, minus anything that looks like a val/test photo ----
extra = add_info(read_records(EXTRA)) if EXTRA else []
held = np.array([r['phash'] for r in records if r.get('split') in ('val', 'test')], dtype=np.uint64)
n_drop = 0
for r in extra:
    if r['w'] == 0:
        r['split'] = None; continue
    d = popcount64(np.uint64(r['phash']) ^ held) if len(held) else np.array([99])
    if (d <= PHASH_DIST + 3).any():          # a bit stricter than the split rule
        r['split'] = None; n_drop += 1
    else:
        r['split'] = 'train'
print(f'Extra photos: {len(extra)} | removed as val/test look-alikes: {n_drop}')
records = records + extra

used = [r for r in records if r.get('split')]
print('\nPhotos per source/split:\n', pd.crosstab(pd.Series([r['source'] for r in used], name='source'),
                                                   pd.Series([r['split'] for r in used], name='split')))
print('\nSpots per class/split:\n', pd.crosstab(pd.Series([b[0] for r in used for b in r['boxes']], name='class'),
                                                 pd.Series([r['split'] for r in used for b in r['boxes']], name='split')))

# %%
# 4) Masks: every spot (box) becomes a filled oval (AcneAI used circles). Value 0 = skin, 1..5 = type, 6 = acne of unknown type
def type_share(r):
    """Share of each type in a photo, or None if unknown (untyped spots / no spots)."""
    if r['role'] != 'typed' or not r['boxes'] or any(b[0] not in TYPES for b in r['boxes']):
        return None
    c = np.array([sum(b[0] == t for b in r['boxes']) for t in TYPES], np.float32)
    return c / c.sum()

def boxes_px(r, W, H):
    return [((cx - w / 2) * W, (cy - h / 2) * H, (cx + w / 2) * W, (cy + h / 2) * H)
            for _, cx, cy, w, h in r['boxes']]

def make_mask(i):
    r = records[i]; out = MASK_DIR / f'{i:06d}.png'
    if out.exists():
        return
    W, H = r['w'], r['h']
    m = np.zeros((H, W), np.uint8)
    items = sorted(zip(r['boxes'], boxes_px(r, W, H)), key=lambda z: -(z[1][2] - z[1][0]) * (z[1][3] - z[1][1]))
    for b, (x1, y1, x2, y2) in items:                # big spots first, small ones drawn on top
        val = TYPES.index(b[0]) + 1 if b[0] in TYPES else 6
        cx, cy = int(round((x1 + x2) / 2)), int(round((y1 + y2) / 2))
        ax, ay = max(1, int(round((x2 - x1) / 2))), max(1, int(round((y2 - y1) / 2)))
        cv2.ellipse(m, (cx, cy), (ax, ay), 0, 0, 360, int(val), -1)
    cv2.imwrite(str(out), m)

idx_used = [i for i, r in enumerate(records) if r.get('split')]
with ThreadPoolExecutor(8) as ex:
    list(ex.map(make_mask, idx_used))
print('Masks ready:', len(idx_used))

def items_for(split):
    paths, masks, shares = [], [], []
    for i in idx_used:
        r = records[i]
        if r['split'] != split or Path(r['path']).suffix.lower() not in {'.jpg', '.jpeg', '.png'}:
            continue
        s = type_share(r)
        paths.append(r['path']); masks.append(str(MASK_DIR / f'{i:06d}.png'))
        shares.append(s if s is not None else np.zeros(NT, np.float32))
    return paths, masks, np.stack(shares).astype('float32')

TR, VA, TE = items_for('train'), items_for('val'), items_for('test')
for n, d in (('train', TR), ('val', VA), ('test', TE)):
    print(f'{n:5s}: {len(d[0])} photos | with known type %: {int((d[2].sum(1) > 0).sum())}')

# %%
# 5) Model: U-Net decoder on an EfficientNetV2-S encoder, 3 outputs (spot map, type map, type share)
import tensorflow as tf
for g in tf.config.list_physical_devices('GPU'):
    tf.config.experimental.set_memory_growth(g, True)
from tensorflow import keras
from tensorflow.keras import layers

keras.utils.set_random_seed(SEED)
keras.mixed_precision.set_global_policy('mixed_float16')
strategy = tf.distribute.MirroredStrategy()
print('TensorFlow', tf.__version__, '| GPUs:', strategy.num_replicas_in_sync)
AUTOTUNE = tf.data.AUTOTUNE

def conv_block(x, f):
    for _ in range(2):
        x = layers.Conv2D(f, 3, padding='same', use_bias=False)(x)
        x = layers.GroupNormalization(groups=8)(x)
        x = layers.Activation('swish')(x)
    return x

def build_model():
    base = keras.applications.EfficientNetV2S(include_top=False, weights='imagenet',
                                              input_shape=(IMG, IMG, 3), include_preprocessing=True)
    # skip connections = last encoder layer at each resolution (1/2, 1/4, 1/8, 1/16)
    skips = {}
    for l in base.layers:
        try:
            s = l.output.shape
        except Exception:
            continue
        if len(s) == 4 and s[1] is not None:
            skips[int(s[1])] = l.output
    feats = [skips[IMG // f] for f in (16, 8, 4, 2)]
    encoder = keras.Model(base.input, [base.output] + feats, name='effnetv2s_encoder')

    inp = keras.Input((IMG, IMG, 3))
    deep, *skip_feats = encoder(inp, training=False)        # BatchNorm of the encoder stays frozen
    x = deep
    for f, s in zip((256, 128, 64, 32), skip_feats):
        x = layers.UpSampling2D(2, interpolation='bilinear')(x)
        x = layers.Concatenate()([x, s])
        x = conv_block(x, f)
    x = layers.UpSampling2D(2, interpolation='bilinear')(x)
    x = conv_block(x, 16)
    spot = layers.Conv2D(1, 1, activation='sigmoid', dtype='float32', name='spot')(x)
    typ  = layers.Conv2D(NT, 1, activation='softmax', dtype='float32', name='type')(x)
    g = layers.GlobalAveragePooling2D()(deep)
    g = layers.Dropout(0.4)(g)
    share = layers.Dense(NT, activation='softmax', dtype='float32', name='share')(g)
    return keras.Model(inp, {'spot': spot, 'type': typ, 'share': share}, name='way3_unet_effnetv2s'), encoder

# ---- losses (each returns one value per photo) ----
def spot_loss(y, p):
    y = tf.cast(y, tf.float32); p = tf.clip_by_value(tf.cast(p, tf.float32), 1e-6, 1 - 1e-6)
    bce = -tf.reduce_mean(POS_WEIGHT * y * tf.math.log(p) + (1 - y) * tf.math.log(1 - p), axis=[1, 2, 3])
    inter = tf.reduce_sum(y * p, axis=[1, 2, 3])
    dice = 1 - (2 * inter + 1) / (tf.reduce_sum(y, axis=[1, 2, 3]) + tf.reduce_sum(p, axis=[1, 2, 3]) + 1)
    return bce + dice

def type_loss(y, p):
    """Cross-entropy only on pixels of spots whose type is known (label 0..4); 255 = ignore."""
    y = tf.cast(y[..., 0], tf.int32); valid = tf.cast(y < NT, tf.float32)
    ce = keras.losses.sparse_categorical_crossentropy(tf.where(y < NT, y, 0), tf.cast(p, tf.float32))
    return tf.reduce_sum(ce * valid, axis=[1, 2]) / tf.maximum(tf.reduce_sum(valid, axis=[1, 2]), 1.0)

def share_loss(y, p):
    """Soft cross-entropy; photos with unknown type % have an all-zero target -> no loss."""
    return -tf.reduce_sum(tf.cast(y, tf.float32) * tf.math.log(tf.clip_by_value(tf.cast(p, tf.float32), 1e-7, 1.0)), axis=-1)

LOSSES  = {'spot': spot_loss, 'type': type_loss, 'share': share_loss}
WEIGHTS = {'spot': W_SPOT, 'type': W_TYPE, 'share': W_SHARE}

def make_optimizer(lr):
    opt = keras.optimizers.AdamW(learning_rate=lr, weight_decay=0.02, clipnorm=2.0)
    opt.exclude_from_weight_decay(var_names=['bias', 'gamma', 'beta', 'bn', 'normalization'])
    return opt

with strategy.scope():
    model, encoder = build_model()
print(f'{model.count_params():,} parameters')

# %%
# 6) Data pipeline: random zoom crops (small spots look bigger), flips, mild colour changes
def load_pair(img_path, mask_path):
    img = tf.cast(tf.io.decode_image(tf.io.read_file(img_path), channels=3, expand_animations=False), tf.float32)
    m = tf.io.decode_png(tf.io.read_file(mask_path), channels=1)
    return img, m

def to_targets(m, share):
    m = tf.cast(m, tf.int32)
    spot = tf.cast(m > 0, tf.float32)
    typ = tf.where((m >= 1) & (m <= NT), m - 1, 255)
    return {'spot': spot, 'type': tf.cast(typ, tf.float32), 'share': share}

def train_map(img_path, mask_path, share):
    img, m = load_pair(img_path, mask_path)
    H, W = tf.cast(tf.shape(img)[0], tf.float32), tf.cast(tf.shape(img)[1], tf.float32)
    big = tf.random.uniform([]) < 0.4                       # 40 %: almost the whole photo (type % stays valid)
    s = tf.where(big, tf.random.uniform([], 0.85, 1.0), tf.random.uniform([], ZOOM_MIN, 0.85))
    side = s * tf.minimum(H, W)
    y0 = tf.random.uniform([], 0, H - side + 1e-3); x0 = tf.random.uniform([], 0, W - side + 1e-3)
    box = tf.stack([y0 / H, x0 / W, (y0 + side) / H, (x0 + side) / W])[None]
    img = tf.image.crop_and_resize(img[None], box, [0], [IMG, IMG], method='bilinear')[0]
    m = tf.image.crop_and_resize(tf.cast(m, tf.float32)[None], box, [0], [IMG, IMG], method='nearest')[0]
    if_flip = tf.random.uniform([]) < 0.5
    img = tf.where(if_flip, tf.image.flip_left_right(img), img)
    m = tf.where(if_flip, tf.image.flip_left_right(m), m)
    x = img / 255.0
    x = tf.image.random_brightness(x, 0.2)
    x = tf.image.random_contrast(x, 0.8, 1.2)
    x = tf.image.random_saturation(x, 0.85, 1.15)
    x = tf.image.random_hue(x, 0.02)
    img = tf.clip_by_value(x, 0.0, 1.0) * 255.0
    share = tf.where(s >= 0.85, share, tf.zeros_like(share))    # zoomed crop: whole-face % unknown
    return img, to_targets(m, share)

def eval_map(img_path, mask_path, share):
    img, m = load_pair(img_path, mask_path)
    S = tf.maximum(tf.shape(img)[0], tf.shape(img)[1])
    img = tf.image.resize(tf.image.pad_to_bounding_box(img, 0, 0, S, S), [IMG, IMG])
    m = tf.image.resize(tf.image.pad_to_bounding_box(tf.cast(m, tf.float32), 0, 0, S, S), [IMG, IMG], method='nearest')
    return img, to_targets(m, share)

def make_ds(items, train):
    ds = tf.data.Dataset.from_tensor_slices(items)
    if train:
        ds = ds.shuffle(len(items[0]), seed=SEED, reshuffle_each_iteration=True).repeat()
        ds = ds.map(train_map, num_parallel_calls=AUTOTUNE)
        return ds.batch(BATCH, drop_remainder=True).prefetch(AUTOTUNE)
    return ds.map(eval_map, num_parallel_calls=AUTOTUNE).batch(BATCH).prefetch(AUTOTUNE)

train_ds, val_ds = make_ds(TR, True), make_ds(VA, False)
STEPS = max(1, min(MAX_STEPS, len(TR[0]) // BATCH))
print(f'{STEPS} steps per epoch ({STEPS * BATCH} photos), {EPOCHS} epochs max')

# %%
# 7) Train (decoder first, then everything). Best model = best VAL score (spot Dice − type-% error)
CKPT = OUT / 'way3_unet_effnetv2s.keras'

def val_score(m, ds):
    inter = union = 0.0; errs = []
    for x, y in ds:
        p = m(x, training=False)
        ps, ys = tf.cast(p['spot'] > 0.5, tf.float32), y['spot']
        inter += float(tf.reduce_sum(ps * ys)); union += float(tf.reduce_sum(ps) + tf.reduce_sum(ys))
        ok = tf.reduce_sum(y['share'], -1) > 0
        if bool(tf.reduce_any(ok)):
            errs.append(tf.abs(tf.boolean_mask(p['share'], ok) - tf.boolean_mask(y['share'], ok)).numpy() * 100)
    dice = 2 * inter / max(union, 1.0)
    mae = float(np.concatenate(errs).mean()) if errs else 0.0
    return dice, mae

LAST, STATE_F, DONE_F = OUT / 'last.keras', OUT / 'train_state.json', OUT / 'TRAIN_DONE'
state = json.load(open(STATE_F)) if STATE_F.exists() else dict(epoch=-1, best=-1e9, bad=0, hours=0.0)

class Keeper(keras.callbacks.Callback):
    """Keeps the best model, saves a resume point after every epoch, early-stops, and watches the time budget."""
    def __init__(self, state):
        super().__init__(); self.s, self.t0, self.stopped = state, time.time(), False
        self.h0 = state['hours']
    def on_epoch_end(self, epoch, logs=None):
        dice, mae = val_score(self.model, val_ds)
        score = dice - mae / 100
        if not math.isfinite(score):                            # NaN: keep the last good checkpoint, stop
            print('    ❌ loss became NaN — stopped, last good checkpoint kept'); self.model.stop_training = True; return
        hrs = self.h0 + (time.time() - self.t0) / 3600
        print(f'  — val spot Dice {dice:.3f} | val type-% error {mae:.2f} | score {score:.4f} | {hrs:.2f} h total')
        if score > self.s['best']:
            self.s['best'], self.s['bad'] = score, 0
            self.model.save(CKPT); print('    ✔ saved best model')
        else:
            self.s['bad'] += 1
            if self.s['bad'] >= PATIENCE:
                print('    early stop'); self.stopped = True
        if hrs > TRAIN_HOURS:
            print('    time budget reached'); self.stopped = True
        self.model.save(LAST)                                   # resume point
        self.s.update(epoch=epoch, hours=hrs)
        json.dump(self.s, open(STATE_F, 'w'))
        backup_checkpoint(f'epoch {epoch + 1}')                  # Kaggle: survives a restart (Colab: Drive)
        if self.stopped:
            self.model.stop_training = True

def cosine_from(start_epoch):
    """Warmup + cosine learning rate for the full-network phase, continuing from start_epoch after a resume."""
    total = max(1, EPOCHS - WARM_EPOCHS - 1); done = min(max(0, start_epoch - WARM_EPOCHS), total - 1)
    lr_now = LR_ALL * (0.02 + 0.98 * 0.5 * (1 + math.cos(math.pi * done / total)))
    return keras.optimizers.schedules.CosineDecay(initial_learning_rate=1e-6, warmup_target=lr_now, warmup_steps=STEPS,
                                                  decay_steps=max(1, (total - done) * STEPS), alpha=0.02)

if not DONE_F.exists():
    if LAST.exists() and state['epoch'] >= 0:
        with strategy.scope():
            model = keras.models.load_model(LAST, compile=False)
            encoder = model.get_layer('effnetv2s_encoder')
        print(f"▶ Resuming after epoch {state['epoch'] + 1} ({state['hours']:.2f} h done, best score {state['best']:.4f})")
    start = state['epoch'] + 1
    keeper = Keeper(state)
    if start < WARM_EPOCHS:
        with strategy.scope():
            encoder.trainable = False
            model.compile(optimizer=make_optimizer(LR_HEAD), loss=LOSSES, loss_weights=WEIGHTS)
        model.fit(train_ds, steps_per_epoch=STEPS, initial_epoch=start, epochs=WARM_EPOCHS, callbacks=[keeper], verbose=2)
        start = WARM_EPOCHS
    if not keeper.stopped and start < EPOCHS:
        with strategy.scope():
            encoder.trainable = True
            for l in encoder.layers:                            # BatchNorm stays frozen: unfrozen BN + float16 -> NaN
                if isinstance(l, layers.BatchNormalization): l.trainable = False
            model.compile(optimizer=make_optimizer(cosine_from(start)), loss=LOSSES, loss_weights=WEIGHTS)
        model.fit(train_ds, steps_per_epoch=STEPS, initial_epoch=start, epochs=EPOCHS, callbacks=[keeper], verbose=2)
    DONE_F.write_text('ok')
    backup_checkpoint('training finished')
    print(f"Training finished: {keeper.s['hours']:.2f} h in total")
else:
    print('Training already finished — using the saved best model.')
best = keras.models.load_model(CKPT, compile=False)

# %%
# 8) Prediction on a whole photo: zoom tiles -> average maps -> blobs = spots -> count per type -> %
def tile_windows(S, g):
    if g == 1:
        return [(0, 0, S, S)]
    t = max(32, int(round(S * TILE_FRAC[g])))
    pos = np.linspace(0, S - t, g).round().astype(int)
    return [(int(x), int(y), int(x) + t, int(y) + t) for y in pos for x in pos]

def predict_maps(m, img_rgb, grids):
    """Spot probability (S,S), type probabilities (S,S,5) and whole-face type share (5,)."""
    H, W = img_rgb.shape[:2]; S = max(H, W)
    canvas = np.zeros((S, S, 3), np.float32); canvas[:H, :W] = img_rgb
    wins = [w for g in grids for w in tile_windows(S, g)]
    spot = np.zeros((S, S), np.float32); typ = np.zeros((S, S, NT), np.float32); cnt = np.zeros((S, S), np.float32)
    share = None
    for k in range(0, len(wins), 4):
        part = wins[k:k + 4]
        x = tf.convert_to_tensor(np.stack([cv2.resize(canvas[y0:y1, x0:x1], (IMG, IMG), interpolation=cv2.INTER_LINEAR)
                                           for x0, y0, x1, y1 in part]), tf.float32)
        p1, p2 = m(x, training=False), m(tf.image.flip_left_right(x), training=False)
        ps = (p1['spot'].numpy() + p2['spot'].numpy()[:, :, ::-1]) / 2
        pt = (p1['type'].numpy() + p2['type'].numpy()[:, :, ::-1]) / 2
        sh = (p1['share'].numpy() + p2['share'].numpy()) / 2
        for j, (x0, y0, x1, y1) in enumerate(part):
            t = x1 - x0
            spot[y0:y1, x0:x1] += cv2.resize(ps[j, ..., 0], (t, t), interpolation=cv2.INTER_LINEAR)
            typ[y0:y1, x0:x1] += cv2.resize(pt[j], (t, t), interpolation=cv2.INTER_LINEAR)
            cnt[y0:y1, x0:x1] += 1
            if (x0, y0, x1, y1) == (0, 0, S, S):
                share = sh[j]
    cnt = np.maximum(cnt, 1)
    return (spot / cnt)[:H, :W], (typ / cnt[..., None])[:H, :W], share

def find_spots(spot, typ, thr):
    """Blobs of the spot map -> list of (box x1,y1,x2,y2, type index, confidence)."""
    H, W = spot.shape
    min_area = max(2, MIN_AREA * (max(H, W) / IMG) ** 2)
    n, lab, stats, _ = cv2.connectedComponentsWithStats((spot >= thr).astype(np.uint8), connectivity=8)
    out = []
    for k in range(1, n):
        x, y, w, h, area = stats[k]
        if area < min_area:
            continue
        pix = lab[y:y + h, x:x + w] == k
        t = int(typ[y:y + h, x:x + w][pix].mean(0).argmax())
        out.append(((x, y, x + w, y + h), t, float(spot[y:y + h, x:x + w][pix].mean())))
    return out

def percentages(counts):
    tot = sum(counts.values())
    if tot == 0: return {t: 0 for t in TYPES}
    raw = {t: 100 * counts[t] / tot for t in TYPES}
    out = {t: int(math.floor(v)) for t, v in raw.items()}
    for t in sorted(TYPES, key=lambda t: raw[t] - out[t], reverse=True)[:100 - sum(out.values())]:
        out[t] += 1
    return out

def to_percent(P, thr):
    """Shares below thr -> 0 %, the rest re-scaled to 100 %. Always keeps the top type."""
    P = np.atleast_2d(P); Q = np.where(P >= thr, P, 0.0)
    top = np.eye(P.shape[1])[P.argmax(1)]
    s = Q.sum(1, keepdims=True)
    return np.where(s > 0, Q / np.maximum(s, 1e-9), top) * 100

print('Prediction functions ready.')

# %%
# 9) Choose zoom tiles + thresholds on VAL, then the final TEST (same typed test photos as Way 1 / 2)
def iou(a, b):
    iw = min(a[2], b[2]) - max(a[0], b[0]); ih = min(a[3], b[3]) - max(a[1], b[1])
    if iw <= 0 or ih <= 0: return 0.0
    inter = iw * ih
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)

def typed_rows(split, grids):
    rows = []
    for i in idx_used:
        r = records[i]
        if r['split'] != split or r['role'] != 'typed' or not r['boxes'] or any(b[0] not in TYPES for b in r['boxes']):
            continue
        img = cv2.imread(r['path'])
        if img is None: continue
        H, W = img.shape[:2]
        spot, typ, share = predict_maps(best, cv2.cvtColor(img, cv2.COLOR_BGR2RGB).astype(np.float32), grids)
        rows.append(dict(gt_t=[b[0] for b in r['boxes']], gt_b=boxes_px(r, W, H), spot=spot.astype(np.float16),
                         typ=typ.astype(np.float16), share=share, true=type_share(r)))
    return rows

def spots_eval(rows, thr):
    n_gt, found, named = Counter(), Counter(), Counter(); n_pred = n_ok = 0
    counts_pct = []
    for row in rows:
        spots = sorted(find_spots(row['spot'], row['typ'], thr), key=lambda s: -s[2])
        c = Counter(TYPES[t] for _, t, _ in spots)
        tot = sum(c.values())
        counts_pct.append(np.array([c[t] / tot if tot else 0 for t in TYPES]))
        used_gt = set(); n_pred += len(spots)
        for t in row['gt_t']: n_gt[t] += 1
        for b, t, _ in spots:
            best_j, best_v = None, MATCH_IOU
            for j, g in enumerate(row['gt_b']):
                if j in used_gt: continue
                cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
                v = iou(b, g)
                if g[0] <= cx <= g[2] and g[1] <= cy <= g[3]:
                    v = max(v, MATCH_IOU)          # blob centre inside the real spot = found
                if v >= best_v and (best_j is None or v > best_v):
                    best_j, best_v = j, v
            if best_j is not None:
                used_gt.add(best_j); n_ok += 1; found[row['gt_t'][best_j]] += 1
                if TYPES[t] == row['gt_t'][best_j]: named[row['gt_t'][best_j]] += 1
    G = sum(n_gt.values()); rec, prec = sum(found.values()) / max(G, 1), n_ok / max(n_pred, 1)
    return dict(spots_found=rec, spots_found_and_named=sum(named.values()) / max(G, 1), spot_precision=prec,
                spot_F1=2 * prec * rec / max(prec + rec, 1e-9),
                found_per_type={t: round(found[t] / max(n_gt[t], 1), 3) for t in TYPES},
                found_and_named_per_type={t: round(named[t] / max(n_gt[t], 1), 3) for t in TYPES},
                real_spots_per_type=dict(n_gt)), np.stack(counts_pct)

def pct_eval(P, Y, thr):
    Q, T = to_percent(P, thr), Y * 100
    err, pres = np.abs(Q - T), (Q > 0) == (T > 0)
    return dict(pct_MAE=float(err.mean()), pct_MAE_per_type=dict(zip(TYPES, err.mean(0).round(2).tolist())),
                presence_acc=float(pres.mean()), presence_acc_per_type=dict(zip(TYPES, pres.mean(0).round(3).tolist())),
                main_type_acc=float((Q.argmax(1) == T.argmax(1)).mean()))

ZERO_GRID = [round(float(t), 2) for t in np.arange(0.0, 0.41, 0.02)]
tune = []
for grids in GRID_OPTIONS:
    rows = typed_rows('val', grids)
    Y = np.stack([r['true'] for r in rows]); P_share = np.stack([r['share'] for r in rows])
    for thr in THR_OPTIONS:
        sp, P_count = spots_eval(rows, thr)
        print(f"  VAL zoom {grids} thr {thr}: spots found {sp['spots_found']*100:.1f}% | "
              f"found & named {sp['spots_found_and_named']*100:.1f}% | spot F1 {sp['spot_F1']:.3f}")
        for src, P in (('share head', P_share), ('spot counts', P_count), ('blend', (P_share + P_count) / 2)):
            for z in ZERO_GRID:
                e = pct_eval(P, Y, z)
                tune.append(dict(grids=str(grids), thr=thr, source=src, zero=z, spot_F1=sp['spot_F1'],
                                 found_named=sp['spots_found_and_named'], pct_MAE=e['pct_MAE'], presence=e['presence_acc']))
tune = pd.DataFrame(tune)
# spots: best spot F1 ; percentages: lowest % error (ties -> higher presence accuracy)
seg_best = tune.sort_values('spot_F1', ascending=False).iloc[0]
BEST_KEY, BEST_THR = seg_best['grids'], float(seg_best['thr'])
BEST_GRIDS = {str(g): g for g in GRID_OPTIONS}[BEST_KEY]
pct_rows = tune[(tune.grids == BEST_KEY) & (tune.thr == BEST_THR)].sort_values(['pct_MAE', 'presence'], ascending=[True, False])
BEST_SRC, BEST_ZERO = pct_rows.iloc[0]['source'], float(pct_rows.iloc[0]['zero'])
print(pct_rows.groupby('source').first()[['zero', 'pct_MAE', 'presence']].round(3))
print(f'-> chosen on VAL: zoom tiles {BEST_GRIDS}, spot threshold {BEST_THR}, % from "{BEST_SRC}", zero-threshold {BEST_ZERO}')

test_rows = typed_rows('test', BEST_GRIDS)
Y_te = np.stack([r['true'] for r in test_rows])
SPOTS_TEST, P_count_te = spots_eval(test_rows, BEST_THR)
P_share_te = np.stack([r['share'] for r in test_rows])
P_final = {'share head': P_share_te, 'spot counts': P_count_te, 'blend': (P_share_te + P_count_te) / 2}[BEST_SRC]
PCT_TEST = pct_eval(P_final, Y_te, BEST_ZERO)

# pixel Dice of the spot map on ALL test photos (also the acne-only ones)
inter = union = 0.0
for x, y in make_ds(TE, False):
    p = tf.cast(best(x, training=False)['spot'] >= BEST_THR, tf.float32)
    inter += float(tf.reduce_sum(p * y['spot'])); union += float(tf.reduce_sum(p) + tf.reduce_sum(y['spot']))
DICE_TEST = 2 * inter / max(union, 1.0)

print(f'\nTEST photos with known type %: {len(test_rows)} (Way 1 / Way 2 used 114)')
print('WAY 3 — TYPE PERCENTAGES (TEST):', json.dumps(PCT_TEST, indent=2))
print('WAY 3 — SPOTS (TEST):', json.dumps(SPOTS_TEST, indent=2))
print(f'WAY 3 — spot-map pixel Dice (TEST): {DICE_TEST:.3f}')

# %%
# 10) Comparison with all earlier ways + save everything
rows = []
for name, d in EARLIER.items():
    rows.append((name, d['pct_MAE'], d['presence_acc'], d['spots_found'], d['found_named']))
rows.append(('Way 3 (U-Net + EffNetV2-S)', round(PCT_TEST['pct_MAE'], 2), round(PCT_TEST['presence_acc'] * 100, 1),
             round(SPOTS_TEST['spots_found'] * 100, 1), round(SPOTS_TEST['spots_found_and_named'] * 100, 1)))
cmp = pd.DataFrame(rows, columns=['Model', '% error (lower=better)', 'Type present acc %',
                                  'Spots found %', 'Spots found & named %'])
print(cmp.to_string(index=False))
print('\nWay 3 per type — present accuracy %:',
      {t: round(v * 100, 1) for t, v in PCT_TEST['presence_acc_per_type'].items()})
print('Way 3 per type — spots found & named %:',
      {t: round(v * 100, 1) for t, v in SPOTS_TEST['found_and_named_per_type'].items()})
print(f"Way 3 main-type accuracy: {PCT_TEST['main_type_acc'] * 100:.1f}%")

cmp.to_csv(OUT / 'all_ways_comparison.csv', index=False)
tune.to_csv(OUT / 'val_tuning.csv', index=False)
json.dump(dict(model_file='way3_unet_effnetv2s.keras', img_size=IMG, zoom_grids=list(BEST_GRIDS),
               tile_frac={str(k): v for k, v in TILE_FRAC.items()}, spot_threshold=BEST_THR, min_area_at_640=MIN_AREA,
               percent_source=BEST_SRC, zero_threshold=BEST_ZERO, types=TYPES, input='RGB float32 0..255',
               outputs=dict(spot='(H,W,1) acne probability', type='(H,W,5) type probabilities', share='(5,) type share')),
          open(OUT / 'way3_config.json', 'w'), indent=2)
json.dump(dict(percentages_test=PCT_TEST, spots_test=SPOTS_TEST, pixel_dice_test=DICE_TEST,
               test_photos=len(test_rows), chosen=dict(grids=list(BEST_GRIDS), thr=BEST_THR, source=BEST_SRC, zero=BEST_ZERO),
               datasets=dict(core=[d['name'] for d in ACTIVE], extra_train_only=[d['name'] for d in EXTRA])),
          open(OUT / 'way3_results.json', 'w'), indent=2)
ZIP_PATH = OUT / 'way3_results.zip' if IN_COLAB else Path('/kaggle/working/way3_results.zip')
files_to_zip = [p for p in OUT.iterdir() if p.is_file() and p.name not in (ZIP_PATH.name, 'last.keras')]
with zipfile.ZipFile(ZIP_PATH, 'w', zipfile.ZIP_DEFLATED) as z:
    for p in files_to_zip:
        z.write(p, p.name)
print('\nSaved:', sorted(p.name for p in files_to_zip))
print('Results zip:', ZIP_PATH, '(Google Drive)' if IN_COLAB else '(download it from the Output tab)')

# %%
# 11) Try your own photos (upload a Kaggle Dataset with your photos via + Add Input, then run this cell)
import urllib.request
import matplotlib.pyplot as plt

YUNET = str(WORK / 'face_detection_yunet_2023mar.onnx')
if not os.path.exists(YUNET):
    urllib.request.urlretrieve('https://github.com/opencv/opencv_zoo/raw/main/models/'
                               'face_detection_yunet/face_detection_yunet_2023mar.onnx', YUNET)
FACE_SIDE = 1024

def crop_face(img):
    H, W = img.shape[:2]
    fd = cv2.FaceDetectorYN.create(YUNET, '', (W, H), 0.6)
    _, faces = fd.detect(img)
    if faces is None:
        return img, False
    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])[:4]
    cx, cy, s = x + w / 2, y + h / 2, max(w, h) * 1.25
    x1, y1 = int(max(0, cx - s / 2)), int(max(0, cy - 0.6 * s))
    x2, y2 = int(min(W, cx + s / 2)), int(min(H, cy + 0.5 * s))
    return img[y1:y2, x1:x2], True

def analyze_photo(path):
    img = cv2.imread(str(path))
    if img is None:
        return None, None, {'error': 'Could not read this file as an image.'}
    face, found = crop_face(img)
    fh, fw = face.shape[:2]
    s = FACE_SIDE / max(fh, fw)
    face = cv2.resize(face, (round(fw * s), round(fh * s)), interpolation=cv2.INTER_CUBIC if s > 1 else cv2.INTER_AREA)
    spot, typ, share = predict_maps(best, cv2.cvtColor(face, cv2.COLOR_BGR2RGB).astype(np.float32), BEST_GRIDS)
    spots = find_spots(spot, typ, BEST_THR)
    counts = {t: sum(1 for _, k, _ in spots if TYPES[k] == t) for t in TYPES}
    tot = sum(counts.values())
    P_count = np.array([counts[t] / tot if tot else 0 for t in TYPES])
    P = {'share head': share, 'spot counts': P_count, 'blend': (share + P_count) / 2}[BEST_SRC]
    pct = to_percent(P, BEST_ZERO)[0]
    pct_int = percentages({t: v for t, v in zip(TYPES, pct)})
    top = TYPES[int(pct.argmax())]
    res = dict(faceFound=found, faceSize=f'{fw}x{fh}px', totalSpots=tot, counts=counts, typePercentages=pct_int,
               acneType=top, severity=SEVERITY[top], cystFlag=pct_int['Cyst'] > 0)
    if tot == 0:
        res['message'] = 'No clear acne spots found'
    if min(fh, fw) < 400:
        small = 'Face is small in this photo: take a closer, sharper photo for a reliable result'
        res['message'] = f"{res['message']} | {small}" if 'message' in res else small
    return face, (spot, typ, spots), res

COLORS = {'Blackheads': (40, 40, 40), 'Cyst': (180, 0, 180), 'Papules': (0, 0, 255),
          'Pustules': (0, 200, 255), 'Whiteheads': (255, 255, 255)}
if IN_COLAB:                       # Colab: choose photos from your computer
    from google.colab import files
    up_dir = WORK / 'my_photos'; up_dir.mkdir(exist_ok=True)
    photos = []
    for name, data in files.upload().items():
        (up_dir / name).write_bytes(data); photos.append(str(up_dir / name))
else:                              # Kaggle: photos from an added dataset
    photos = [p for p in sorted(glob.glob('/kaggle/input/**/*', recursive=True))
              if Path(p).suffix.lower() in IMG_EXT and '/raw/' not in p]
print(len(photos), 'photos to check')
for p in photos[:30]:
    face, maps, res = analyze_photo(p)
    if face is None:
        print(p, res); continue
    vis = face.copy()
    for (x1, y1, x2, y2), k, _ in maps[2]:             # outlines only for checking — the app shows only %
        cv2.rectangle(vis, (int(x1), int(y1)), (int(x2), int(y2)), COLORS[TYPES[k]], 2)
    fig, (a, b) = plt.subplots(1, 2, figsize=(12, 5), gridspec_kw={'width_ratios': [1.2, 1]})
    a.imshow(cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)); a.axis('off'); a.set_title(Path(p).name)
    bars = b.barh(TYPES, [res['typePercentages'][t] for t in TYPES], color='#4C78A8')
    b.bar_label(bars, labels=[f"{res['typePercentages'][t]}% ({res['counts'][t]})" for t in TYPES], padding=4)
    b.set_xlim(0, 120); b.invert_yaxis(); b.set_title(f"{res['totalSpots']} spots | main: {res['acneType']}")
    plt.tight_layout(); plt.show()
    print(json.dumps(res, indent=2))
