# %% [markdown]
# # Acne Care AI — Phase 1: acne-type percentages (two-stage CNN pipeline)
#
# **Stage A — YOLOv8m detector** finds every acne spot (1 class: `acne`).
# Trained on EWU + ACNE04 (lesion-typed version), all lesion types merged into one class.
#
# **Stage B — EfficientNetV2-S classifier (TensorFlow / Keras)** labels each detected spot as
# Blackheads / Cyst / Papules / Pustules / Whiteheads (+ a `Background` class that
# throws away false detections).
#
# Stage A uses Ultralytics YOLOv8 (the standard way to train YOLO); everything else is TensorFlow/Keras,
# like your existing `acne_type_model.keras`. Stage A can also be exported to TensorFlow (step 10).
#
# **Output:** spots of each type ÷ total spots × 100. A type that isn't present = 0 %.
#
# ### Before you run
# 1. `Runtime → Change runtime type → T4 GPU`.
# 2. Make a free Roboflow account → *Settings → API key*. In Colab, open the 🔑 **Secrets**
#    panel (left sidebar) and add a secret named `ROBOFLOW_API_KEY` (turn on notebook access).
#    If you skip this, the notebook will ask for the key in a hidden prompt.
# 3. `Runtime → Run all`.
#
# Everything important (split manifest, checkpoints, final models, metrics, plots) is saved
# to **Google Drive → `MyDrive/acne_phase1/`**. If Colab disconnects, just **Run all again**:
# finished stages are skipped and detector training resumes from its last epoch.

# %%
# 0) GPU check + installs
!nvidia-smi --query-gpu=name,memory.total --format=csv
%pip install -q ultralytics roboflow imagehash   # TensorFlow is already installed in Colab

# %%
# 1) Config
import os, json, math, random, shutil, time
from pathlib import Path
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import yaml
import cv2
from PIL import Image

from google.colab import drive
drive.mount('/content/drive')

DRIVE_DIR = Path('/content/drive/MyDrive/acne_phase1')   # everything you keep goes here
WORK      = Path('/content/work')                        # fast local disk (lost on disconnect)
RAW_DIR   = WORK / 'raw'
DET_DIR   = WORK / 'det_dataset'
CROP_DIR  = WORK / 'crops'
RUNS_DIR  = DRIVE_DIR / 'runs'
for p in (DRIVE_DIR, WORK, RAW_DIR, RUNS_DIR):
    p.mkdir(parents=True, exist_ok=True)

SEED = 42
random.seed(SEED); np.random.seed(SEED)

# Roboflow Universe datasets. version=None -> use the newest version of that dataset.
#   role 'typed'     : boxes carry the lesion type (used by Stage A AND Stage B)
#   role 'acne_only' : every box is just "acne" (ACNE04; used by Stage A + background crops)
#   (all three were checked on Roboflow Universe: Object Detection, CC BY 4.0)
DATASETS = [
    # ~1.6k images | Blackheads, Cysts, Nodules, Papules, Pustules, Whiteheads | 13 versions
    dict(name='ewu', workspace='east-west-university-dhaka-bangladesh', project='acne-detection-olqno',
         version=None, role='typed', required=True),
    # ACNE04, ~1.4k images. Its downloadable version 1 has only ONE class, 'fore' (= every acne spot),
    # so it is used as 'acne_only': teaches Stage A to find spots + gives Background crops for Stage B.
    dict(name='acne04', workspace='andrei-dore-5lz05', project='acne04',
         version=1, role='acne_only', required=True),
    # small extra ACNE04 subset, 200 images | cyst, nodule, papule, pustule | version 1
    dict(name='acne04_small', workspace='detection-used', project='acne04-lc88b',
         version=1, role='typed', required=False),
]
HARD_NEG_SOURCES = {'acne04'}   # datasets whose photos have ALL spots labelled (safe for hard negatives)

TYPES     = ['Blackheads', 'Cyst', 'Papules', 'Pustules', 'Whiteheads']
BG        = 'Background'
CLS_NAMES = TYPES + [BG]
BG_IDX    = CLS_NAMES.index(BG)
SEVERITY  = {'Blackheads': 'Mild', 'Whiteheads': 'Mild',
             'Papules': 'Moderate', 'Pustules': 'Moderate', 'Cyst': 'Severe'}  # Phase 2 replaces this

# Split (done by *groups* of duplicate images, so no face leaks into val/test)
VAL_FRAC, TEST_FRAC = 0.15, 0.10
PHASH_DIST = 5                  # near-duplicate threshold (Hamming distance of 64-bit pHash)

# Stage A — detector
EXPORT_TF_DETECTOR = True      # also save the detector as a TensorFlow SavedModel (step 10)
DET_WEIGHTS   = 'yolov8m.pt'    # 'yolo11m.pt' is a drop-in, slightly stronger alternative
DET_EPOCHS    = 80
DET_PATIENCE  = 25
DET_IMGSZ_MAX = 1024            # real size is picked automatically from the images (640–1024)
DET_BATCH     = -1              # -1 = auto-fit to T4 memory

# Stage B — classifier
CLS_IMG         = 256
CROP_PAD        = 0.40          # context around each spot (40 % of lesion size per side)
CROP_STORE      = 320           # crops are stored at this size, then resized to CLS_IMG
MIN_CROP        = 32            # px, smallest crop taken from the original photo
CLS_EPOCHS      = 40
CLS_WARM_EPOCHS = 2             # head-only epochs before unfreezing the backbone
CLS_BATCH       = 64
CLS_LR_HEAD     = 1e-3
CLS_LR_BACKBONE = 2e-4
CLS_PATIENCE    = 10
RAND_BG_PER_IMG = 2             # random skin patches per image for the Background class
RAND_BG_FRAC    = 0.35          # random Background crops <= 35 % of acne crops per split
HARD_NEG_MAX    = 3000          # detector false positives used as Background (train only)

print('Drive folder:', DRIVE_DIR)

# %%
# 2) Download datasets from Roboflow (YOLOv8 format)
from roboflow import Roboflow
import getpass

RF_KEY = None
try:
    from google.colab import userdata
    RF_KEY = userdata.get('ROBOFLOW_API_KEY')
except Exception:
    pass
if not RF_KEY:
    RF_KEY = getpass.getpass('Roboflow API key (hidden): ')
rf = Roboflow(api_key=RF_KEY)

# Other project IDs to try if the first one has no downloadable version
EXTRA_PROJECTS = {}
MAX_VERSION_PROBE = 30

def find_version(proj, project_id):
    """Newest version number. Universe projects often return an empty list from versions(),
    so fall back to probing version numbers 1..MAX_VERSION_PROBE."""
    try:
        vs = [int(str(x.version).split('/')[-1]) for x in proj.versions()]
        if vs:
            return max(vs)
    except Exception:
        pass
    found, misses = None, 0
    for v in range(1, MAX_VERSION_PROBE + 1):
        try:
            proj.version(v); found, misses = v, 0
        except Exception:
            misses += 1
            if found is not None and misses >= 5:
                break
    if found is None:
        raise RuntimeError(f'no downloadable version found for project "{project_id}"')
    return found

def download(ds):
    out = RAW_DIR / ds['name']
    if (out / 'data.yaml').exists():
        return out
    ws = rf.workspace(ds['workspace'])
    errors = []
    for pid in [ds['project']] + EXTRA_PROJECTS.get(ds['name'], []):
        try:
            proj = ws.project(pid)
            v = ds['version'] or find_version(proj, pid)
            print(f"Downloading {ds['name']} ({ds['workspace']}/{pid}) v{v} ...")
            proj.version(v).download('yolov8', location=str(out), overwrite=True)
            if (out / 'data.yaml').exists():
                return out
            errors.append(f'{pid}: download finished but data.yaml is missing')
        except Exception as e:
            errors.append(f'{pid}: {e}')
    raise RuntimeError(' | '.join(errors))

ACTIVE = []
for ds in DATASETS:
    try:
        download(ds)
        ACTIVE.append(ds)
    except Exception as e:
        if ds['required']:
            raise RuntimeError(f"Could not download required dataset {ds['name']}: {e}. "
                               f"Open its Roboflow page, check the version number and set version=N.")
        print(f"⚠️  Skipping optional dataset {ds['name']}: {e}")
print('Using datasets:', [d['name'] for d in ACTIVE])

# %%
# 3) Parse labels, map class names, find duplicates, make a leak-free split
import imagehash

IMG_EXT = {'.jpg', '.jpeg', '.png', '.bmp', '.webp'}
MANIFEST = DRIVE_DIR / 'split_manifest_v2.json'      # v2: ACNE04 'fore' boxes kept as acne
GENERIC_ACNE = {'fore', 'acne', 'object', 'acne vulgaris'}  # untyped "acne spot" labels -> Stage A only

def map_type(name):
    n = str(name).strip().lower().replace('-', ' ').replace('_', ' ')
    if 'black' in n:  return 'Blackheads'
    if 'white' in n:  return 'Whiteheads'
    if 'papul' in n:  return 'Papules'
    if 'pustul' in n: return 'Pustules'
    if 'cyst' in n or 'nodul' in n: return 'Cyst'      # nodules are merged into Cyst
    return None                                         # dark spot, scar, unlabeled ... dropped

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
        elif len(vals) % 2 == 0:                       # polygon -> bounding box
            xs, ys = vals[0::2], vals[1::2]
            cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
            w, h = max(xs) - min(xs), max(ys) - min(ys)
        else:
            continue
        if w > 0 and h > 0:
            out.append((c, cx, cy, w, h))
    return out

def image_info(path):
    with Image.open(path) as im:
        w, h = im.size
        ph = imagehash.phash(im.convert('L'))
    return w, h, int(str(ph), 16)

def popcount64(x):
    if hasattr(np, 'bitwise_count'):
        return np.bitwise_count(x)
    return np.unpackbits(x.view(np.uint8).reshape(*x.shape, 8), axis=-1).sum(-1)

def build_manifest():
    records = []
    for ds in ACTIVE:
        root, names = RAW_DIR / ds['name'], read_names(RAW_DIR / ds['name'])
        print(ds['name'], 'classes:', names)
        for img in sorted(root.rglob('*')):
            if img.suffix.lower() not in IMG_EXT or img.parent.name != 'images':
                continue
            lbl = img.parent.parent / 'labels' / (img.stem + '.txt')
            boxes = []
            for c, cx, cy, w, h in parse_label(lbl):
                if ds['role'] == 'acne_only':
                    t = 'acne'
                else:
                    name = str(names[c]).strip().lower() if c < len(names) else ''
                    t = map_type(name) or ('acne' if name in GENERIC_ACNE else None)
                    if t is None:
                        continue
                boxes.append([t, cx, cy, w, h])
            records.append(dict(path=str(img), source=ds['name'], role=ds['role'], boxes=boxes,
                                orig_split=img.parent.parent.name,
                                key=f"{ds['name']}::{img.stem.split('.rf.')[0]}"))
    print('Reading sizes + perceptual hashes for', len(records), 'images ...')
    with ThreadPoolExecutor(8) as ex:
        infos = list(ex.map(image_info, [r['path'] for r in records]))
    for r, (w, h, _) in zip(records, infos):
        r['w'], r['h'] = w, h

    # union-find: same Roboflow source image (augmented copies) OR near-identical pHash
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
    H = np.array([x[2] for x in infos], dtype=np.uint64)
    for s in range(0, n, 512):
        d = popcount64(H[s:s + 512, None] ^ H[None, :])
        for a, b in zip(*np.nonzero(d <= PHASH_DIST)):
            a += s
            if a < b: union(a, b)

    groups = defaultdict(list)
    for i in range(n): groups[find(i)].append(i)
    print(f'{n} images -> {len(groups)} unique groups (duplicates/augmented copies merged)')

    # stratify groups by their rarest lesion type so every split gets rare classes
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
                keep = idxs                                     # augmented copies are fine in train
            else:                                               # val/test: ONE clean image per group
                clean = [i for i in idxs if records[i]['orig_split'] in ('valid', 'test')]
                keep = [(clean or idxs)[0]]
            for i in idxs:
                records[i]['split'] = split if i in keep else None
    return records

if MANIFEST.exists() and {r['source'] for r in json.load(open(MANIFEST))} == {d['name'] for d in ACTIVE}:
    records = json.load(open(MANIFEST)); print('Loaded split manifest from Drive.')
else:
    records = build_manifest(); json.dump(records, open(MANIFEST, 'w')); print('Saved', MANIFEST)

# ---- dataset report (copy into your FYP report) ----
import pandas as pd
used = [r for r in records if r.get('split')]
img_tab = pd.crosstab(pd.Series([r['source'] for r in used], name='source'),
                      pd.Series([r['split'] for r in used], name='split'))
box_tab = pd.crosstab(pd.Series([b[0] for r in used for b in r['boxes']], name='class'),
                      pd.Series([r['split'] for r in used for b in r['boxes']], name='split'))
print('\nImages per source/split:\n', img_tab)
print('\nBoxes per class/split:\n', box_tab)
img_tab.to_csv(DRIVE_DIR / 'dataset_images.csv'); box_tab.to_csv(DRIVE_DIR / 'dataset_boxes.csv')
low = [t for t in TYPES if box_tab.get('train', pd.Series()).get(t, 0) < 300]
if low:
    print(f'\n⚠️  Few training boxes for {low}. Accuracy for these will be lower — add more data if you can.')

# %%
# 4) Stage A dataset: one class "acne", images pre-resized so the 2 Colab CPUs aren't the bottleneck
train_sides = sorted(max(r['w'], r['h']) for r in used if r['split'] == 'train')
IMGSZ_DET = int(min(DET_IMGSZ_MAX, max(640, round(train_sides[len(train_sides) // 2] / 32) * 32)))
print('Detector image size:', IMGSZ_DET)

def put_image(src, dst_stem):
    with Image.open(src) as im:
        w, h = im.size
        if max(w, h) <= IMGSZ_DET * 1.05:
            dst = dst_stem.with_suffix(Path(src).suffix.lower())
            try: os.link(src, dst)
            except OSError: shutil.copy2(src, dst)
            return
        s = IMGSZ_DET / max(w, h)
        im.convert('RGB').resize((round(w * s), round(h * s)), Image.LANCZOS) \
          .save(dst_stem.with_suffix('.jpg'), quality=95)

def build_det_dataset():
    if (DET_DIR / 'data.yaml').exists():
        return
    shutil.rmtree(DET_DIR, ignore_errors=True)
    for s in ('train', 'val', 'test'):
        (DET_DIR / 'images' / s).mkdir(parents=True); (DET_DIR / 'labels' / s).mkdir(parents=True)
    jobs = []
    for i, r in enumerate(records):
        if not r.get('split'): continue
        stem = f'{i:06d}'
        lines = [f'0 {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}' for _, cx, cy, w, h in r['boxes']]
        (DET_DIR / 'labels' / r['split'] / f'{stem}.txt').write_text('\n'.join(lines))
        jobs.append((r['path'], DET_DIR / 'images' / r['split'] / stem))
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda a: put_image(*a), jobs))
    yaml.safe_dump(dict(path=str(DET_DIR), train='images/train', val='images/val',
                        test='images/test', names={0: 'acne'}), open(DET_DIR / 'data.yaml', 'w'))

build_det_dataset()
rel = [max(b[3] * r['w'], b[4] * r['h']) / max(r['w'], r['h']) * IMGSZ_DET for r in used for b in r['boxes']]
print(f'Median spot size at {IMGSZ_DET}px: {np.median(rel):.1f}px  (below ~8px is very hard to detect)')

# %%
# 5) Stage A: train YOLOv8m (resumes automatically after a disconnect)
from ultralytics import YOLO

DET_RUN = RUNS_DIR / 'stageA_det'
DET_DONE, DET_LAST, DET_BEST = DET_RUN / 'DONE', DET_RUN / 'weights' / 'last.pt', DET_RUN / 'weights' / 'best.pt'

if DET_DONE.exists():
    print('Stage A already trained.')
elif DET_LAST.exists():
    print('Resuming Stage A from', DET_LAST)
    try:
        YOLO(str(DET_LAST)).train(resume=True)
    except Exception as e:          # e.g. "training already finished" after early stopping
        print('Resume not needed / not possible:', e)
    DET_DONE.write_text('ok')
else:
    YOLO(DET_WEIGHTS).train(
        data=str(DET_DIR / 'data.yaml'), epochs=DET_EPOCHS, patience=DET_PATIENCE,
        imgsz=IMGSZ_DET, batch=DET_BATCH, workers=4, seed=SEED, deterministic=False,
        optimizer='SGD', lr0=0.01, lrf=0.01, momentum=0.937, weight_decay=5e-4,
        warmup_epochs=3, cos_lr=True, close_mosaic=10,
        # augmentations tuned for faces + tiny lesions
        mosaic=1.0, mixup=0.1, scale=0.5, translate=0.1, degrees=10, shear=0.0,
        fliplr=0.5, flipud=0.0, hsv_h=0.01, hsv_s=0.5, hsv_v=0.4,
        max_det=300, project=str(RUNS_DIR), name='stageA_det', exist_ok=True, plots=True)
    DET_DONE.write_text('ok')

det_test = YOLO(str(DET_BEST)).val(data=str(DET_DIR / 'data.yaml'), split='test', imgsz=IMGSZ_DET,
                                    batch=8, conf=0.001, iou=0.6, plots=True,
                                    project=str(RUNS_DIR), name='stageA_test', exist_ok=True)
DET_METRICS = dict(mAP50=float(det_test.box.map50), mAP50_95=float(det_test.box.map),
                   precision=float(det_test.box.mp), recall=float(det_test.box.mr))
print('Stage A TEST:', json.dumps(DET_METRICS, indent=2))

# %%
# 6) Stage B crops: real lesions (typed datasets) + random skin patches as Background
def square_crop(img, cx, cy, side):
    H, W = img.shape[:2]
    x1, y1 = int(round(cx - side / 2)), int(round(cy - side / 2))
    x2, y2 = x1 + int(round(side)), y1 + int(round(side))
    crop = img[max(0, y1):min(H, y2), max(0, x1):min(W, x2)]
    if crop.size == 0:
        return None
    pads = (max(0, -y1), max(0, y2 - H), max(0, -x1), max(0, x2 - W))
    if any(pads):
        crop = cv2.copyMakeBorder(crop, *pads, cv2.BORDER_REPLICATE)
    return crop

def make_crop(img, cx, cy, lesion_side):
    """Same function is used for training crops AND at inference — keep them identical."""
    side = max(lesion_side * (1 + 2 * CROP_PAD), MIN_CROP)
    crop = square_crop(img, cx, cy, side)
    if crop is None:
        return None
    interp = cv2.INTER_AREA if crop.shape[0] > CROP_STORE else cv2.INTER_CUBIC
    return cv2.resize(crop, (CROP_STORE, CROP_STORE), interpolation=interp)

def to_px(b, W, H):
    _, cx, cy, w, h = b
    return (cx - w / 2) * W, (cy - h / 2) * H, (cx + w / 2) * W, (cy + h / 2) * H

def overlaps(a, b):
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])

def expand(b, f):
    cx, cy, w, h = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2, (b[2] - b[0]) * f, (b[3] - b[1]) * f
    return cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2

REL_SIZES = [max(b[3] * r['w'], b[4] * r['h']) / max(r['w'], r['h']) for r in used for b in r['boxes']]

def crops_for_record(i):
    r = records[i]; out = []
    img = cv2.imread(r['path'])
    if img is None: return out
    H, W = img.shape[:2]; rng = random.Random(SEED + i)
    gt = [to_px(b, W, H) for b in r['boxes']]
    if r['role'] == 'typed':
        for k, b in enumerate(r['boxes']):
            x1, y1, x2, y2 = gt[k]
            c = make_crop(img, (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1))
            if c is not None and b[0] in TYPES:      # untyped 'acne' boxes are not used by Stage B
                out.append((b[0], f'{i:06d}_{k:03d}.jpg', c))
    sizes = [max(g[2] - g[0], g[3] - g[1]) for g in gt] or [s * max(W, H) for s in rng.sample(REL_SIZES, 5)]
    got = 0
    for _ in range(RAND_BG_PER_IMG * 20):
        if got >= RAND_BG_PER_IMG: break
        s0 = max(rng.choice(sizes), 12)
        if W <= 2 * s0 or H <= 2 * s0: continue
        cx, cy = rng.uniform(s0, W - s0), rng.uniform(s0, H - s0)
        core = (cx - s0 / 2, cy - s0 / 2, cx + s0 / 2, cy + s0 / 2)
        if any(overlaps(core, expand(g, 1.5)) for g in gt): continue
        c = make_crop(img, cx, cy, s0)
        if c is not None:
            out.append((BG, f'r{i:06d}_{got}.jpg', c)); got += 1
    return out

def build_crops():
    if (CROP_DIR / 'DONE').exists(): return
    shutil.rmtree(CROP_DIR, ignore_errors=True)
    for s in ('train', 'val', 'test'):
        for c in CLS_NAMES: (CROP_DIR / s / c).mkdir(parents=True)
    idxs = [i for i, r in enumerate(records) if r.get('split')]
    def job(i):
        for cls, name, crop in crops_for_record(i):
            cv2.imwrite(str(CROP_DIR / records[i]['split'] / cls / name), crop, [cv2.IMWRITE_JPEG_QUALITY, 95])
    with ThreadPoolExecutor(4) as ex: list(ex.map(job, idxs))
    rng = random.Random(SEED)                     # cap random Background so it doesn't dominate
    for s in ('train', 'val', 'test'):
        pos = sum(len(list((CROP_DIR / s / t).glob('*.jpg'))) for t in TYPES)
        bg = sorted((CROP_DIR / s / BG).glob('r*.jpg')); rng.shuffle(bg)
        for f in bg[int(pos * RAND_BG_FRAC):]: f.unlink()
    (CROP_DIR / 'DONE').write_text('ok')

build_crops()

# %%
# 7) Hard negatives: detector false positives on fully-labelled ACNE04 train photos -> Background
def build_hard_negatives():
    flag = CROP_DIR / 'HARDNEG_DONE'
    if flag.exists(): return
    det = YOLO(str(DET_BEST)); n = 0
    cand = [i for i, r in enumerate(records) if r.get('split') == 'train' and r['source'] in HARD_NEG_SOURCES]
    random.Random(SEED).shuffle(cand)
    for i in cand:
        if n >= HARD_NEG_MAX: break
        img = cv2.imread(records[i]['path'])
        if img is None: continue
        H, W = img.shape[:2]
        gt = [expand(to_px(b, W, H), 1.3) for b in records[i]['boxes']]
        res = det.predict(img, imgsz=IMGSZ_DET, conf=0.30, iou=0.5, max_det=300, verbose=False)[0]
        for k, (x1, y1, x2, y2) in enumerate(res.boxes.xyxy.cpu().numpy()):
            if any(overlaps((x1, y1, x2, y2), g) for g in gt): continue
            c = make_crop(img, (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1))
            if c is not None:
                cv2.imwrite(str(CROP_DIR / 'train' / BG / f'h{i:06d}_{k:03d}.jpg'), c); n += 1
    print('Hard negatives added:', n); flag.write_text(str(n))

build_hard_negatives()
for s in ('train', 'val', 'test'):
    print(s, {c: len(list((CROP_DIR / s / c).glob('*.jpg'))) for c in CLS_NAMES})

# %%
# 8) Stage B: fine-tune EfficientNetV2-S on the crops — TensorFlow / Keras
import tensorflow as tf
from tensorflow import keras
from sklearn.metrics import accuracy_score, f1_score, classification_report, confusion_matrix, ConfusionMatrixDisplay
import matplotlib.pyplot as plt

for g in tf.config.list_physical_devices('GPU'):          # share the T4 with the YOLO detector
    tf.config.experimental.set_memory_growth(g, True)
try:
    import torch; torch.cuda.empty_cache()                 # free memory YOLO (Stage A) was holding
except Exception:
    pass
keras.utils.set_random_seed(SEED)
keras.mixed_precision.set_global_policy('mixed_float16')   # T4 tensor cores -> ~2x faster
print('TensorFlow', tf.__version__, '| Keras', keras.__version__, '| GPU:', tf.config.list_physical_devices('GPU'))

CLS_CKPT = DRIVE_DIR / 'acne_type_classifier.keras'
CLS_META = DRIVE_DIR / 'acne_type_classifier.json'
CLS_DONE = DRIVE_DIR / 'CLS_DONE'
AUTOTUNE = tf.data.AUTOTUNE

def list_split(split):
    items = [(str(p), ci) for ci, c in enumerate(CLS_NAMES) for p in sorted((CROP_DIR / split / c).glob('*.jpg'))]
    return [p for p, _ in items], np.array([y for _, y in items], dtype=np.int32)

def load_img(path):
    img = tf.io.decode_jpeg(tf.io.read_file(path), channels=3)
    return tf.cast(img, tf.float32)                        # 0..255, CROP_STORE x CROP_STORE

def augment(img):
    S = float(CROP_STORE)
    # random-resized-crop (also simulates detector box jitter)
    area = tf.random.uniform([], 0.55, 1.0)
    r = tf.exp(tf.random.uniform([], math.log(0.8), math.log(1.25)))
    h = tf.cast(tf.minimum(tf.sqrt(area / r) * S, S), tf.int32)
    w = tf.cast(tf.minimum(tf.sqrt(area * r) * S, S), tf.int32)
    img = tf.image.resize(tf.image.random_crop(img, [h, w, 3]), [CLS_IMG, CLS_IMG])
    img = tf.image.random_flip_left_right(img)
    img = tf.image.random_flip_up_down(img)
    k = tf.random.uniform([], 0, 4, dtype=tf.int32)        # 90° rotations: lesions have no "up"
    img = tf.image.rot90(img, k)
    # colour: small hue change only — colour separates pustules (yellow/white) from papules (red)
    x = img / 255.0
    x = tf.image.random_brightness(x, 0.25)
    x = tf.image.random_contrast(x, 0.75, 1.25)
    x = tf.image.random_saturation(x, 0.85, 1.15)
    x = tf.image.random_hue(x, 0.02)
    img = tf.clip_by_value(x, 0.0, 1.0) * 255.0
    # phone-camera blur (20 %): downscale then upscale
    def blur(t):
        f = tf.random.uniform([], 0.45, 0.85)
        s = tf.cast(f * CLS_IMG, tf.int32)
        return tf.image.resize(tf.image.resize(t, [s, s]), [CLS_IMG, CLS_IMG])
    img = tf.cond(tf.random.uniform([]) < 0.2, lambda: blur(img), lambda: img)
    return img

def eval_prep(img):
    return tf.image.resize(img, [CLS_IMG, CLS_IMG])

def make_train_ds(paths, labels):
    """Soft class balancing: each class is sampled ~ sqrt(its count)."""
    per_class, weights = [], []
    for c in range(len(CLS_NAMES)):
        idx = np.where(labels == c)[0]
        if len(idx) == 0: continue
        d = tf.data.Dataset.from_tensor_slices(([paths[i] for i in idx], labels[idx]))
        per_class.append(d.shuffle(len(idx), seed=SEED, reshuffle_each_iteration=True).repeat())
        weights.append(math.sqrt(len(idx)))
    weights = [w_ / sum(weights) for w_ in weights]
    ds = tf.data.Dataset.sample_from_datasets(per_class, weights=weights, seed=SEED)
    ds = ds.map(lambda p, y: (augment(load_img(p)), tf.one_hot(y, len(CLS_NAMES))), num_parallel_calls=AUTOTUNE)
    return ds.batch(CLS_BATCH, drop_remainder=True).prefetch(AUTOTUNE)

def make_eval_ds(paths):
    ds = tf.data.Dataset.from_tensor_slices(paths).map(lambda p: eval_prep(load_img(p)), num_parallel_calls=AUTOTUNE)
    return ds.batch(128).prefetch(AUTOTUNE)

tr_p, tr_y = list_split('train'); va_p, va_y = list_split('val'); te_p, te_y = list_split('test')
train_ds, val_ds, test_ds = make_train_ds(tr_p, tr_y), make_eval_ds(va_p), make_eval_ds(te_p)
STEPS = max(1, len(tr_p) // CLS_BATCH)
print(f'train {len(tr_p)} | val {len(va_p)} | test {len(te_p)} crops | {STEPS} steps/epoch')

def predict_probs(m, ds, tta=True):
    out = []
    for x in ds:
        p = m(x, training=False)
        if tta:
            p = (p + m(tf.image.flip_left_right(x), training=False) + m(tf.image.flip_up_down(x), training=False)) / 3
        out.append(tf.cast(p, tf.float32).numpy())
    return np.concatenate(out)

def cls_metrics(P, Y):
    pred = P.argmax(1); m = Y < len(TYPES)
    pred5 = P[m, :len(TYPES)].argmax(1)                  # "which of the 5 types" for real lesions
    return dict(acc_6class=float(accuracy_score(Y, pred)),
                macroF1_6class=float(f1_score(Y, pred, average='macro', labels=list(range(len(CLS_NAMES))), zero_division=0)),
                acc_5types=float(accuracy_score(Y[m], pred5)),
                macroF1_5types=float(f1_score(Y[m], pred5, average='macro', labels=list(range(len(TYPES))), zero_division=0)))

def build_classifier():
    base = keras.applications.EfficientNetV2S(include_top=False, weights='imagenet',
                                              input_shape=(CLS_IMG, CLS_IMG, 3),
                                              include_preprocessing=True)   # takes raw 0..255 RGB
    inp = keras.Input((CLS_IMG, CLS_IMG, 3))
    x = base(inp, training=False)              # BatchNorm stays in inference mode (Keras fine-tuning best practice)
    x = keras.layers.GlobalAveragePooling2D()(x)
    x = keras.layers.Dropout(0.3)(x)
    out = keras.layers.Dense(len(CLS_NAMES), activation='softmax', dtype='float32')(x)  # float32 for stable loss
    return keras.Model(inp, out, name='acne_type_effnetv2s'), base

class BestF1(keras.callbacks.Callback):
    """Evaluates macro-F1 on val each epoch, keeps the best model on Drive, early-stops."""
    def __init__(self):
        super().__init__(); self.best, self.bad = -1.0, 0
    def on_epoch_end(self, epoch, logs=None):
        mt = cls_metrics(predict_probs(self.model, val_ds, tta=False), va_y)
        print(f" — val acc5 {mt['acc_5types']:.3f} F1-5 {mt['macroF1_5types']:.3f} acc6 {mt['acc_6class']:.3f}")
        if mt['macroF1_6class'] > self.best:
            self.best, self.bad = mt['macroF1_6class'], 0
            self.model.save(CLS_CKPT); print('   ✔ saved best model')
        else:
            self.bad += 1
            if self.bad >= CLS_PATIENCE:
                print('   early stop'); self.model.stop_training = True

def make_optimizer(lr):
    opt = keras.optimizers.AdamW(learning_rate=lr, weight_decay=0.05, clipnorm=2.0)
    opt.exclude_from_weight_decay(var_names=['bias', 'gamma', 'beta', 'bn', 'normalization'])
    return opt

if not CLS_DONE.exists():
    clf, base = build_classifier()
    loss = keras.losses.CategoricalCrossentropy(label_smoothing=0.1)
    cb = BestF1()
    # phase 1: train only the new head
    base.trainable = False
    clf.compile(optimizer=make_optimizer(CLS_LR_HEAD), loss=loss, metrics=['accuracy'])
    clf.fit(train_ds, steps_per_epoch=STEPS, epochs=CLS_WARM_EPOCHS, callbacks=[cb], verbose=2)
    # phase 2: unfreeze everything, warmup + cosine learning rate
    base.trainable = True
    sched = keras.optimizers.schedules.CosineDecay(
        initial_learning_rate=1e-6, warmup_target=CLS_LR_BACKBONE, warmup_steps=STEPS,
        decay_steps=max(1, (CLS_EPOCHS - CLS_WARM_EPOCHS - 1) * STEPS), alpha=0.01)
    clf.compile(optimizer=make_optimizer(sched), loss=loss, metrics=['accuracy'])   # recompile after unfreezing
    if not cb.model.stop_training:
        clf.fit(train_ds, steps_per_epoch=STEPS, initial_epoch=CLS_WARM_EPOCHS, epochs=CLS_EPOCHS,
                callbacks=[cb], verbose=2)
    json.dump(dict(classes=CLS_NAMES, types=TYPES, img_size=CLS_IMG, crop_pad=CROP_PAD,
                   crop_store=CROP_STORE, min_crop=MIN_CROP, input='RGB float32 0..255'),
              open(CLS_META, 'w'), indent=2)
    CLS_DONE.write_text('ok')

clf = keras.models.load_model(CLS_CKPT)
P = predict_probs(clf, test_ds, tta=True); Y = te_y
CLS_METRICS = cls_metrics(P, Y)
print('Stage B TEST:', json.dumps(CLS_METRICS, indent=2))
print(classification_report(Y, P.argmax(1), labels=list(range(len(CLS_NAMES))), target_names=CLS_NAMES, digits=3, zero_division=0))
fig, ax = plt.subplots(figsize=(7, 6))
ConfusionMatrixDisplay(confusion_matrix(Y, P.argmax(1), labels=list(range(len(CLS_NAMES))), normalize='true'),
                       display_labels=CLS_NAMES).plot(ax=ax, cmap='Blues', values_format='.2f', xticks_rotation=45)
ax.set_title('Stage B — lesion type (test, normalised)'); plt.tight_layout()
plt.savefig(DRIVE_DIR / 'confusion_matrix_stageB.png', dpi=200); plt.show()

# %%
# 9) Full pipeline: detector + classifier -> percentages. Tune detector confidence on VAL, report on TEST.
class AcneAnalyzer:
    def __init__(self, det_path, cls_path, det_conf=0.25, imgsz=IMGSZ_DET):
        self.det, self.imgsz, self.det_conf = YOLO(str(det_path)), imgsz, det_conf
        self.cls = keras.models.load_model(str(cls_path))
        self.bg = CLS_NAMES.index(BG)

    def raw(self, img_bgr, conf_floor=0.05):
        """All candidate spots: detector confidence + classifier probabilities (N, 6)."""
        r = self.det.predict(img_bgr, imgsz=self.imgsz, conf=conf_floor, iou=0.5,
                             augment=True, max_det=300, verbose=False)[0]
        confs = r.boxes.conf.cpu().numpy(); crops, keep = [], []
        for k, (x1, y1, x2, y2) in enumerate(r.boxes.xyxy.cpu().numpy()):
            c = make_crop(img_bgr, (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1))
            if c is not None:
                crops.append(cv2.cvtColor(c, cv2.COLOR_BGR2RGB)); keep.append(k)
        if not crops:
            return np.zeros(0), np.zeros((0, len(CLS_NAMES)))
        x = tf.image.resize(tf.convert_to_tensor(np.stack(crops), tf.float32), [CLS_IMG, CLS_IMG])
        p = (self.cls(x, training=False) + self.cls(tf.image.flip_left_right(x), training=False)) / 2
        return confs[keep], tf.cast(p, tf.float32).numpy()

    def summarize(self, confs, probs, det_conf=None):
        det_conf = self.det_conf if det_conf is None else det_conf
        lab = probs.argmax(1) if len(probs) else np.zeros(0, int)
        keep = (confs >= det_conf) & (lab != self.bg)
        counts = {t: int(((lab == i) & keep).sum()) for i, t in enumerate(TYPES)}
        total = sum(counts.values())
        pct = percentages(counts)
        if total == 0:
            return dict(acneType=None, severity=None, confidence=0.0, totalSpots=0, counts=counts,
                        typePercentages=pct, probs={t: 0.0 for t in TYPES}, cystFlag=False, cystProb=0.0,
                        message='No acne detected')
        top = max(TYPES, key=lambda t: (counts[t], t == 'Cyst'))
        cyst_i = TYPES.index('Cyst')
        return dict(acneType=top, severity=SEVERITY[top],
                    confidence=round(float(probs[keep].max(1).mean()), 4), totalSpots=total, counts=counts,
                    typePercentages=pct, probs={t: round(counts[t] / total, 4) for t in TYPES},
                    cystFlag=counts['Cyst'] > 0,
                    cystProb=round(float(probs[confs >= det_conf, cyst_i].max(initial=0.0)), 4))

    def analyze(self, image):
        img = cv2.imread(str(image)) if not isinstance(image, np.ndarray) else image
        return self.summarize(*self.raw(img))

def percentages(counts):
    """Integer percentages that always add up to 100 (largest-remainder rounding)."""
    tot = sum(counts.values())
    if tot == 0: return {t: 0 for t in TYPES}
    raw = {t: 100 * counts[t] / tot for t in TYPES}
    out = {t: int(math.floor(v)) for t, v in raw.items()}
    for t in sorted(TYPES, key=lambda t: raw[t] - out[t], reverse=True)[:100 - sum(out.values())]:
        out[t] += 1
    return out

def gt_counts(r):
    return {t: sum(1 for b in r['boxes'] if b[0] == t) for t in TYPES}

def pct_float(c):
    tot = sum(c.values()); return np.array([100 * c[t] / tot if tot else 0 for t in TYPES])

analyzer = AcneAnalyzer(DET_BEST, CLS_CKPT)

def collect(split):
    rows = []
    for r in records:
        # only photos where every box has a type (otherwise the "true" percentages are unknown)
        if (r.get('split') == split and r['role'] == 'typed' and r['boxes']
                and all(b[0] in TYPES for b in r['boxes'])):
            img = cv2.imread(r['path'])
            if img is not None: rows.append((gt_counts(r), *analyzer.raw(img)))
    return rows

def evaluate(rows, thr):
    errs, pres = [], []
    for gt, confs, probs in rows:
        pc = analyzer.summarize(confs, probs, thr)['counts']
        errs.append(np.abs(pct_float(pc) - pct_float(gt)))
        pres.append([(pc[t] > 0) == (gt[t] > 0) for t in TYPES])
    errs, pres = np.array(errs), np.array(pres)
    return dict(pct_MAE=float(errs.mean()), pct_MAE_per_type=dict(zip(TYPES, errs.mean(0).round(2).tolist())),
                presence_acc=float(pres.mean()), presence_acc_per_type=dict(zip(TYPES, pres.mean(0).round(3).tolist())))

val_rows = collect('val')
grid = [round(float(x), 2) for x in np.arange(0.10, 0.65, 0.05)]
scores = {t: evaluate(val_rows, t)['pct_MAE'] for t in grid}
BEST_CONF = min(scores, key=scores.get); analyzer.det_conf = BEST_CONF
print('VAL percentage-MAE by detector confidence:', scores, '\n-> chosen conf =', BEST_CONF)

PIPE_METRICS = evaluate(collect('test'), BEST_CONF)
print('FULL PIPELINE TEST:', json.dumps(PIPE_METRICS, indent=2))

# %%
# 10) Save final models, config and all metrics to Drive (use these numbers in your report)
shutil.copy2(DET_BEST, DRIVE_DIR / 'acne_detector_yolov8m.pt')
if EXPORT_TF_DETECTOR and not (DRIVE_DIR / 'acne_detector_saved_model').exists():
    try:   # TensorFlow SavedModel of the detector (needs extra converter packages; takes a few minutes)
        exp = YOLO(str(DET_BEST)).export(format='saved_model', imgsz=IMGSZ_DET)
        shutil.copytree(exp, DRIVE_DIR / 'acne_detector_saved_model', dirs_exist_ok=True)
        print('Detector exported to TensorFlow SavedModel.')
    except Exception as e:
        print('⚠️  TF export failed (the .pt detector still works):', e)
json.dump(dict(det_imgsz=IMGSZ_DET, det_conf=BEST_CONF, det_iou=0.5, det_augment=True,
               cls_arch='keras.applications.EfficientNetV2S', cls_file='acne_type_classifier.keras', cls_img=CLS_IMG, crop_pad=CROP_PAD, crop_store=CROP_STORE, min_crop=MIN_CROP,
               types=TYPES, classes=CLS_NAMES), open(DRIVE_DIR / 'phase1_config.json', 'w'), indent=2)
RESULTS = dict(stageA_detector_test=DET_METRICS, stageB_classifier_test=CLS_METRICS,
               full_pipeline_test=PIPE_METRICS, chosen_det_conf=BEST_CONF)
json.dump(RESULTS, open(DRIVE_DIR / 'phase1_results.json', 'w'), indent=2)
print(json.dumps(RESULTS, indent=2))
print('\nSaved to', DRIVE_DIR, ':', sorted(p.name for p in DRIVE_DIR.iterdir()))
print(f"\nHeadline for the report: lesion-type accuracy = {CLS_METRICS['acc_5types']*100:.1f}% "
      f"(macro-F1 {CLS_METRICS['macroF1_5types']*100:.1f}%), detector mAP@50 = {DET_METRICS['mAP50']*100:.1f}%")

# %%
# 11) Try it on your own photo (best: a well-lit, close, front-facing face photo, no filters)
from google.colab import files
up = files.upload()
for name in up:
    print(name, json.dumps(analyzer.analyze(name), indent=2))
