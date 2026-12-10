# %% [markdown]
# # Acne Care AI — Way 1 v2: YOLO + EfficientNet, improved (Kaggle, 2× T4)
#
# **Goal:** find **every acne spot** on the user's face and name its type
# (Blackheads, Cyst, Papules, Pustules, Whiteheads), then count each type and give the percentages.
#
# **What is new compared with Way 1**
# 1. **Bigger, newer detector:** YOLO11-L (instead of YOLOv8-M), trained at **1024 px** (instead of 640),
#    so small spots look bigger to the model.
# 2. **Zoom tiles in training:** each training photo is also cut into 4 zoomed pieces, so the detector
#    learns to see small blackheads and whiteheads.
# 3. **Zoom tiles at prediction time (the fix for "no spots on my photo"):** the user's face is cut into
#    zoomed pieces, each piece is checked, and the results are joined. The best zoom level is chosen on VAL.
# 4. **Classifier v2:** EfficientNetV2-S at 320 px (instead of 256), new hard negatives from the new detector,
#    and an **ensemble** with your old Way 1 classifier if you upload it.
# 5. **New honest score "spots found":** how many of the real spots of each type the AI finds and names correctly.
#
# The same train/val/test split as Way 1 is used, so the results can be compared fairly.
#
# ### Kaggle setup (once)
# 1. **Settings → Accelerator → GPU T4 x2**, **Internet → On**.
# 2. **Add-ons → Secrets** → `ROBOFLOW_API_KEY` = your Roboflow key (tick it for this notebook).
# 3. **+ Add Input → Upload → New Dataset**, name it e.g. `acne-way1-files`, and upload these 3 files from
#    Google Drive `MyDrive/acne_phase1/`:
#    `split_manifest_v2.json` (same split as Way 1), `acne_detector_yolov8m.pt` (old detector, for the
#    comparison) and `acne_type_classifier.keras` (old classifier, for the ensemble).
#    All three are optional, but without the manifest the comparison with Way 1 is less exact.
# 4. *(For testing your own photos)* make a second dataset, e.g. `my-face-photos`, with your face photos.
# 5. Training takes **about 8–9 hours**. Use **Save Version → Save & Run All (Commit)**, so it runs in the
#    background even if you close the browser or your laptop sleeps. Download the results later from the
#    version's **Output** tab: `way1_v2_results.zip`.

# %%
# 0) GPU check + installs (TensorFlow and PyTorch are already installed on Kaggle)
!nvidia-smi --query-gpu=name,memory.total --format=csv
%pip install -q ultralytics roboflow imagehash

# %%
# 1) Config
import os, json, math, random, shutil, glob, time
from pathlib import Path
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import yaml
import cv2
from PIL import Image

OUT      = Path('/kaggle/working/way1_v2')   # what you keep (models, results) — Kaggle saves this folder
WORK     = Path('/tmp/acne_work')            # big temporary files (datasets, tiles, crops)
RAW_DIR  = WORK / 'raw'
DET_DIR  = WORK / 'det_v2'
CROP_DIR = WORK / 'crops_v2'
RUNS_DIR = OUT / 'runs'
for p in (OUT, WORK, RAW_DIR, RUNS_DIR):
    p.mkdir(parents=True, exist_ok=True)

SEED = 42
random.seed(SEED); np.random.seed(SEED)

# Same 3 datasets and roles as Way 1 (all CC BY 4.0, Roboflow Universe)
DATASETS = [
    dict(name='ewu', workspace='east-west-university-dhaka-bangladesh', project='acne-detection-olqno',
         version=None, role='typed', required=True),
    dict(name='acne04', workspace='andrei-dore-5lz05', project='acne04',
         version=1, role='acne_only', required=True),
    dict(name='acne04_small', workspace='detection-used', project='acne04-lc88b',
         version=1, role='typed', required=False),
]
HARD_NEG_SOURCES = {'acne04'}    # photos where ALL spots are labelled (safe for hard negatives)

TYPES     = ['Blackheads', 'Cyst', 'Papules', 'Pustules', 'Whiteheads']
BG        = 'Background'
CLS_NAMES = TYPES + [BG]
BG_IDX    = CLS_NAMES.index(BG)
SEVERITY  = {'Blackheads': 'Mild', 'Whiteheads': 'Mild',
             'Papules': 'Moderate', 'Pustules': 'Moderate', 'Cyst': 'Severe'}
VAL_FRAC, TEST_FRAC, PHASH_DIST = 0.15, 0.10, 5
GENERIC_ACNE = {'fore', 'acne', 'object', 'acne vulgaris'}

# ---- Stage A: detector ----
DET_WEIGHTS   = 'yolo11l.pt'     # fallback to 'yolov8l.pt' happens automatically if this can't be loaded
DET_IMGSZ     = 1024
DET_EPOCHS    = 200              # upper limit; DET_HOURS stops it earlier
DET_HOURS     = 5.5              # time budget for detector training (whole notebook ≈ 8–9 h)
DET_PATIENCE  = 40
DET_BATCH     = 12               # total for both GPUs (6 each). If "CUDA out of memory": use 8
TRAIN_TILES   = True             # add 4 zoomed tiles per training photo
TILE_FRAC     = {1: 1.0, 2: 0.6, 3: 0.42}   # tile side as a fraction of the photo, for a g×g grid
GRID_OPTIONS  = [(1,), (1, 2), (1, 2, 3)]   # zoom levels tried at prediction time (best chosen on VAL)

# ---- Stage B: classifier ----
CLS_IMG         = 320
CROP_PAD        = 0.40           # same crop rule as Way 1 (needed for the ensemble)
CROP_STORE      = 384
MIN_CROP        = 32
CLS_EPOCHS      = 40
CLS_WARM_EPOCHS = 2
CLS_BATCH       = 64             # total for both GPUs
CLS_LR_HEAD     = 1e-3
CLS_LR_BACKBONE = 2e-4
CLS_PATIENCE    = 8
RAND_BG_PER_IMG = 2
RAND_BG_FRAC    = 0.35
HARD_NEG_MAX    = 4000
CLS_CHUNK       = 32             # crops classified at once at prediction time (memory-safe)

# ---- Matching rule for the "spots found" score ----
MATCH_IOU = 0.30                 # a found spot counts if its box overlaps the real box by ≥ 30 %

# Way 1 results on the same test photos (from your Colab run) — used if the old models are not uploaded
WAY1 = dict(mAP50=0.314, pct_MAE=13.70, presence_acc=0.823, stageB_acc5=0.762)

def find_input(name):
    hits = sorted(glob.glob(f'/kaggle/input/**/{name}', recursive=True))
    return Path(hits[0]) if hits else None

OLD_MANIFEST, OLD_DET, OLD_CLS = (find_input('split_manifest_v2.json'),
                                  find_input('acne_detector_yolov8m.pt'),
                                  find_input('acne_type_classifier.keras'))
print('Uploaded from Way 1 -> manifest:', OLD_MANIFEST, '| old detector:', OLD_DET, '| old classifier:', OLD_CLS)

# %%
# 2) Download datasets from Roboflow (YOLOv8 format). The key comes from Kaggle Secrets.
from roboflow import Roboflow

try:
    from kaggle_secrets import UserSecretsClient
    RF_KEY = UserSecretsClient().get_secret('ROBOFLOW_API_KEY')
except Exception:
    RF_KEY = os.environ.get('ROBOFLOW_API_KEY')
if not RF_KEY:
    raise RuntimeError('Add the secret ROBOFLOW_API_KEY in Add-ons → Secrets and tick it for this notebook.')
rf = Roboflow(api_key=RF_KEY)

MAX_VERSION_PROBE = 30

def find_version(proj, project_id):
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
    proj = rf.workspace(ds['workspace']).project(ds['project'])
    v = ds['version'] or find_version(proj, ds['project'])
    print(f"Downloading {ds['name']} v{v} ...")
    proj.version(v).download('yolov8', location=str(out), overwrite=True)
    return out

ACTIVE = []
for ds in DATASETS:
    try:
        download(ds); ACTIVE.append(ds)
    except Exception as e:
        if ds['required']:
            raise RuntimeError(f"Could not download required dataset {ds['name']}: {e}")
        print(f"⚠️  Skipping optional dataset {ds['name']}: {e}")
print('Using datasets:', [d['name'] for d in ACTIVE])

# %%
# 3) Same leak-free split as Way 1 (uploaded manifest if available, otherwise rebuilt with the same code + seed)
import imagehash
import pandas as pd

IMG_EXT = {'.jpg', '.jpeg', '.png', '.bmp', '.webp'}

def map_type(name):
    n = str(name).strip().lower().replace('-', ' ').replace('_', ' ')
    if 'black' in n:  return 'Blackheads'
    if 'white' in n:  return 'Whiteheads'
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
    print(f'{n} images -> {len(groups)} unique groups')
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
        for old in ('/content/work/raw', '/kaggle/working/raw'):
            r['path'] = r['path'].replace(old, str(RAW_DIR))
    print('✅ Using the SAME split as Way 1:', OLD_MANIFEST)
else:
    records = build_manifest()
    print('Rebuilt the split with the same code + seed as Way 1.')
json.dump(records, open(OUT / 'split_manifest_v2.json', 'w'))
missing = [r for r in records if r.get('split') and not os.path.exists(r['path'])]
if missing:
    print(f'⚠️  {len(missing)} images from the manifest are missing (a dataset version may have changed). They are skipped.')
    for r in missing: r['split'] = None

used = [r for r in records if r.get('split')]
print('\nImages per source/split:\n', pd.crosstab(pd.Series([r['source'] for r in used], name='source'),
                                                   pd.Series([r['split'] for r in used], name='split')))
print('\nBoxes per class/split:\n', pd.crosstab(pd.Series([b[0] for r in used for b in r['boxes']], name='class'),
                                                 pd.Series([r['split'] for r in used for b in r['boxes']], name='split')))

# %%
# 4) Stage A dataset (one class "acne"): full photos + 4 zoomed tiles per TRAIN photo. VAL/TEST = full photos.
def tile_windows(W, H, g):
    """g×g overlapping windows covering the photo, each TILE_FRAC[g] of its size."""
    if g == 1:
        return [(0, 0, W, H)]
    tw, th = max(32, int(round(W * TILE_FRAC[g]))), max(32, int(round(H * TILE_FRAC[g])))
    xs = np.linspace(0, W - tw, g).round().astype(int)
    ys = np.linspace(0, H - th, g).round().astype(int)
    return [(int(x), int(y), int(x) + tw, int(y) + th) for y in ys for x in xs]

def boxes_px(r, W, H):
    return [((cx - w / 2) * W, (cy - h / 2) * H, (cx + w / 2) * W, (cy + h / 2) * H)
            for _, cx, cy, w, h in r['boxes']]

def yolo_lines(bxs, win):
    """Boxes inside a window, in YOLO format. A box cut by the edge is kept if ≥ 50 % of it is inside."""
    x0, y0, x1, y1 = win; tw, th = x1 - x0, y1 - y0; out = []
    for a, b, c, d in bxs:
        ca, cb, cc, cd = max(a, x0), max(b, y0), min(c, x1), min(d, y1)
        if cc <= ca or cd <= cb:
            continue
        if (cc - ca) * (cd - cb) < 0.5 * (c - a) * (d - b):
            continue
        out.append(f'0 {((ca + cc) / 2 - x0) / tw:.6f} {((cb + cd) / 2 - y0) / th:.6f} '
                   f'{(cc - ca) / tw:.6f} {(cd - cb) / th:.6f}')
    return out

def write_det_item(i):
    r = records[i]; s = r['split']
    img = cv2.imread(r['path'])
    if img is None:
        return 0
    H, W = img.shape[:2]; bxs = boxes_px(r, W, H)
    wins = [(0, 0, W, H)]
    if s == 'train' and TRAIN_TILES:
        wins += tile_windows(W, H, 2)
    n = 0
    for k, win in enumerate(wins):
        lines = yolo_lines(bxs, win)
        if k > 0 and not lines:          # skip empty zoom tiles
            continue
        x0, y0, x1, y1 = win
        stem = f'{i:06d}_{k}'
        cv2.imwrite(str(DET_DIR / 'images' / s / f'{stem}.jpg'), img[y0:y1, x0:x1], [cv2.IMWRITE_JPEG_QUALITY, 95])
        (DET_DIR / 'labels' / s / f'{stem}.txt').write_text('\n'.join(lines))
        n += 1
    return n

if not (DET_DIR / 'data.yaml').exists():
    shutil.rmtree(DET_DIR, ignore_errors=True)
    for s in ('train', 'val', 'test'):
        (DET_DIR / 'images' / s).mkdir(parents=True); (DET_DIR / 'labels' / s).mkdir(parents=True)
    with ThreadPoolExecutor(8) as ex:
        counts = list(ex.map(write_det_item, [i for i, r in enumerate(records) if r.get('split')]))
    yaml.safe_dump(dict(path=str(DET_DIR), train='images/train', val='images/val', test='images/test',
                        names={0: 'acne'}), open(DET_DIR / 'data.yaml', 'w'))
for s in ('train', 'val', 'test'):
    print(s, len(list((DET_DIR / 'images' / s).glob('*.jpg'))), 'detector images')
rel = [max(b[3] * r['w'], b[4] * r['h']) / max(r['w'], r['h']) * DET_IMGSZ for r in used for b in r['boxes']]
print(f'Median spot size on a full photo at {DET_IMGSZ}px: {np.median(rel):.1f}px '
      f'(Way 1 at 640px: {np.median(rel) * 640 / DET_IMGSZ:.1f}px) — zoom tiles make it ~1.7× bigger again')

# %%
# 5) Stage A: train YOLO11-L on both GPUs (≈ DET_HOURS hours), then test mAP (new vs old detector)
import torch
from ultralytics import YOLO

DET_RUN  = RUNS_DIR / 'stageA_v2'
DET_BEST = DET_RUN / 'weights' / 'best.pt'
DET_DONE = DET_RUN / 'DONE'

def train_detector(weights, device):
    YOLO(weights).train(
        data=str(DET_DIR / 'data.yaml'), epochs=DET_EPOCHS, time=DET_HOURS, patience=DET_PATIENCE,
        imgsz=DET_IMGSZ, batch=DET_BATCH, device=device, workers=4, seed=SEED, deterministic=False,
        optimizer='SGD', lr0=0.01, lrf=0.01, momentum=0.937, weight_decay=5e-4,
        warmup_epochs=3, cos_lr=True, close_mosaic=15,
        # augmentations: faces + tiny spots; scale 0.6 = sees spots both smaller and bigger than in the photo
        mosaic=1.0, mixup=0.1, scale=0.6, translate=0.1, degrees=10, shear=0.0,
        fliplr=0.5, flipud=0.0, hsv_h=0.01, hsv_s=0.5, hsv_v=0.4,
        max_det=300, project=str(RUNS_DIR), name='stageA_v2', exist_ok=True, plots=True)

if DET_DONE.exists():
    print('Stage A v2 already trained.')
else:
    t0 = time.time()
    n_gpu = torch.cuda.device_count()
    for w in (DET_WEIGHTS, 'yolov8l.pt'):
        try:
            train_detector(w, [0, 1] if n_gpu >= 2 else 0)
            break
        except Exception as e:
            print(f'⚠️  Training with {w} on {n_gpu} GPUs failed: {e}')
            if DET_BEST.exists():
                break
            try:                                  # second try: single GPU, smaller batch
                DET_BATCH = 8
                train_detector(w, 0)
                break
            except Exception as e2:
                print(f'⚠️  Single-GPU training with {w} also failed: {e2}')
    if not DET_BEST.exists():
        raise RuntimeError('Detector training failed — see the messages above.')
    DET_DONE.write_text('ok')
    print(f'Stage A training time: {(time.time() - t0) / 3600:.2f} h')

def det_test_metrics(weights, imgsz, name):
    r = YOLO(str(weights)).val(data=str(DET_DIR / 'data.yaml'), split='test', imgsz=imgsz, batch=8, conf=0.001,
                               iou=0.6, device=0, plots=True, project=str(RUNS_DIR), name=name, exist_ok=True)
    return dict(mAP50=float(r.box.map50), mAP50_95=float(r.box.map),
                precision=float(r.box.mp), recall=float(r.box.mr))

DET_METRICS = det_test_metrics(DET_BEST, DET_IMGSZ, 'stageA_v2_test')
print('Stage A v2 TEST (full photos):', json.dumps(DET_METRICS, indent=2))
OLD_DET_METRICS = None
if OLD_DET:
    OLD_DET_METRICS = det_test_metrics(OLD_DET, 640, 'stageA_way1_test')
    print('Stage A Way 1 TEST (same photos):', json.dumps(OLD_DET_METRICS, indent=2))
torch.cuda.empty_cache()

# %%
# 6) Prediction with zoom tiles: the face is cut into g×g zoomed pieces, each piece is checked, results joined
det = YOLO(str(DET_BEST))

from torchvision.ops import nms as tv_nms

def merge_boxes(B, C, iou_thr=0.5, iomin_thr=0.7):
    """Remove duplicates from overlapping tiles: normal NMS (IoU ≥ iou_thr), then drop a box that lies
    mostly inside a stronger one (intersection / smaller box ≥ iomin_thr)."""
    k = tv_nms(torch.from_numpy(B).float(), torch.from_numpy(C).float(), iou_thr).numpy()
    B, C = B[k], C[k]                                    # k is sorted by confidence (strongest first)
    area = (B[:, 2] - B[:, 0]) * (B[:, 3] - B[:, 1])
    alive = np.ones(len(B), bool)
    for i in range(len(B)):
        if not alive[i]:
            continue
        iw = np.clip(np.minimum(B[i, 2], B[i + 1:, 2]) - np.maximum(B[i, 0], B[i + 1:, 0]), 0, None)
        ih = np.clip(np.minimum(B[i, 3], B[i + 1:, 3]) - np.maximum(B[i, 1], B[i + 1:, 1]), 0, None)
        inside = iw * ih / np.maximum(np.minimum(area[i], area[i + 1:]), 1e-6) >= iomin_thr
        alive[i + 1:] &= ~inside
    return k[alive]

def detect_spots(detector, img, grids=(1, 2), imgsz=DET_IMGSZ, conf_floor=0.05):
    """All candidate spots on a BGR image: boxes (N,4) in pixels + confidences (N,)."""
    H, W = img.shape[:2]
    wins = [w for g in grids for w in tile_windows(W, H, g)]
    allB, allC = [], []
    for k in range(0, len(wins), 8):
        part = wins[k:k + 8]
        res = detector.predict([img[y0:y1, x0:x1] for x0, y0, x1, y1 in part], imgsz=imgsz,
                               conf=conf_floor, iou=0.5, max_det=300, verbose=False, device=0)
        for (x0, y0, x1, y1), r in zip(part, res):
            b = r.boxes.xyxy.cpu().numpy().astype(np.float32); c = r.boxes.conf.cpu().numpy()
            if not len(b):
                continue
            if (x0, y0, x1, y1) != (0, 0, W, H):
                # drop boxes cut by an inner tile edge (the neighbouring tile sees the whole spot)
                m = 3
                cut = (((b[:, 0] <= m) & (x0 > 0)) | ((b[:, 2] >= x1 - x0 - m) & (x1 < W)) |
                       ((b[:, 1] <= m) & (y0 > 0)) | ((b[:, 3] >= y1 - y0 - m) & (y1 < H)))
                b, c = b[~cut], c[~cut]
            b[:, [0, 2]] += x0; b[:, [1, 3]] += y0
            allB.append(b); allC.append(c)
    if not allB:
        return np.zeros((0, 4), np.float32), np.zeros(0, np.float32)
    B, C = np.concatenate(allB), np.concatenate(allC)
    k = merge_boxes(B, C)
    return B[k], C[k]

print('Zoom-tile prediction ready. Grid options tried on VAL later:', GRID_OPTIONS)

# %%
# 7) Stage B crops: real spots (typed datasets) + random skin patches + NEW hard negatives -> Background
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
    """Same rule for training crops AND prediction (and same as Way 1)."""
    side = max(lesion_side * (1 + 2 * CROP_PAD), MIN_CROP)
    crop = square_crop(img, cx, cy, side)
    if crop is None:
        return None
    interp = cv2.INTER_AREA if crop.shape[0] > CROP_STORE else cv2.INTER_CUBIC
    return cv2.resize(crop, (CROP_STORE, CROP_STORE), interpolation=interp)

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
    gt = boxes_px(r, W, H)
    if r['role'] == 'typed':
        for k, b in enumerate(r['boxes']):
            x1, y1, x2, y2 = gt[k]
            if b[0] in TYPES:
                c = make_crop(img, (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1))
                if c is not None:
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

if not (CROP_DIR / 'DONE').exists():
    shutil.rmtree(CROP_DIR, ignore_errors=True)
    for s in ('train', 'val', 'test'):
        for c in CLS_NAMES: (CROP_DIR / s / c).mkdir(parents=True)
    def job(i):
        for cls, name, crop in crops_for_record(i):
            cv2.imwrite(str(CROP_DIR / records[i]['split'] / cls / name), crop, [cv2.IMWRITE_JPEG_QUALITY, 95])
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(job, [i for i, r in enumerate(records) if r.get('split')]))
    rng = random.Random(SEED)
    for s in ('train', 'val', 'test'):
        pos = sum(len(list((CROP_DIR / s / t).glob('*.jpg'))) for t in TYPES)
        bg = sorted((CROP_DIR / s / BG).glob('r*.jpg')); rng.shuffle(bg)
        for f in bg[int(pos * RAND_BG_FRAC):]: f.unlink()
    (CROP_DIR / 'DONE').write_text('ok')

# hard negatives: the NEW detector's mistakes (with zoom tiles) on fully-labelled ACNE04 train photos
if not (CROP_DIR / 'HARDNEG_DONE').exists():
    n = 0
    cand = [i for i, r in enumerate(records) if r.get('split') == 'train' and r['source'] in HARD_NEG_SOURCES]
    random.Random(SEED).shuffle(cand)
    for i in cand:
        if n >= HARD_NEG_MAX: break
        img = cv2.imread(records[i]['path'])
        if img is None: continue
        H, W = img.shape[:2]
        gt = [expand(g, 1.3) for g in boxes_px(records[i], W, H)]
        B, C = detect_spots(det, img, grids=(1, 2), conf_floor=0.25)
        for k, (x1, y1, x2, y2) in enumerate(B):
            if any(overlaps((x1, y1, x2, y2), g) for g in gt): continue
            c = make_crop(img, (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1))
            if c is not None:
                cv2.imwrite(str(CROP_DIR / 'train' / BG / f'h{i:06d}_{k:03d}.jpg'), c); n += 1
    print('Hard negatives added:', n); (CROP_DIR / 'HARDNEG_DONE').write_text(str(n))
for s in ('train', 'val', 'test'):
    print(s, {c: len(list((CROP_DIR / s / c).glob('*.jpg'))) for c in CLS_NAMES})
torch.cuda.empty_cache()

# %%
# 8) Stage B v2: fine-tune EfficientNetV2-S at 320 px on both GPUs (TensorFlow / Keras) ≈ 1–1.5 h
import tensorflow as tf
for g in tf.config.list_physical_devices('GPU'):          # share the GPUs with the YOLO detector
    tf.config.experimental.set_memory_growth(g, True)
from tensorflow import keras
from sklearn.metrics import accuracy_score, f1_score, classification_report, confusion_matrix, ConfusionMatrixDisplay
import matplotlib.pyplot as plt

keras.utils.set_random_seed(SEED)
keras.mixed_precision.set_global_policy('mixed_float16')
strategy = tf.distribute.MirroredStrategy()
print('TensorFlow', tf.__version__, '| GPUs used for Stage B:', strategy.num_replicas_in_sync)
AUTOTUNE = tf.data.AUTOTUNE
CLS_CKPT = OUT / 'acne_type_classifier_v2.keras'
CLS_DONE = OUT / 'CLS_DONE'

def list_split(split):
    items = [(str(p), ci) for ci, c in enumerate(CLS_NAMES) for p in sorted((CROP_DIR / split / c).glob('*.jpg'))]
    return [p for p, _ in items], np.array([y for _, y in items], dtype=np.int32)

def load_img(path):
    return tf.cast(tf.io.decode_jpeg(tf.io.read_file(path), channels=3), tf.float32)

def augment(img):
    S = float(CROP_STORE)
    area = tf.random.uniform([], 0.55, 1.0)
    r = tf.exp(tf.random.uniform([], math.log(0.8), math.log(1.25)))
    h = tf.cast(tf.minimum(tf.sqrt(area / r) * S, S), tf.int32)
    w = tf.cast(tf.minimum(tf.sqrt(area * r) * S, S), tf.int32)
    img = tf.image.resize(tf.image.random_crop(img, [h, w, 3]), [CLS_IMG, CLS_IMG])
    img = tf.image.random_flip_left_right(img)
    img = tf.image.random_flip_up_down(img)
    img = tf.image.rot90(img, tf.random.uniform([], 0, 4, dtype=tf.int32))
    x = img / 255.0
    x = tf.image.random_brightness(x, 0.25)
    x = tf.image.random_contrast(x, 0.75, 1.25)
    x = tf.image.random_saturation(x, 0.85, 1.15)
    x = tf.image.random_hue(x, 0.02)
    img = tf.clip_by_value(x, 0.0, 1.0) * 255.0
    def blur(t):                                   # phone-camera / small-face blur (30 %)
        s = tf.cast(tf.random.uniform([], 0.3, 0.85) * CLS_IMG, tf.int32)
        return tf.image.resize(tf.image.resize(t, [s, s]), [CLS_IMG, CLS_IMG])
    return tf.cond(tf.random.uniform([]) < 0.3, lambda: blur(img), lambda: img)

def make_train_ds(paths, labels):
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

def make_eval_ds(paths, size):
    ds = tf.data.Dataset.from_tensor_slices(paths).map(lambda p: tf.image.resize(load_img(p), [size, size]),
                                                       num_parallel_calls=AUTOTUNE)
    return ds.batch(32).prefetch(AUTOTUNE)

tr_p, tr_y = list_split('train'); va_p, va_y = list_split('val'); te_p, te_y = list_split('test')
train_ds = make_train_ds(tr_p, tr_y)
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
    pred5 = P[m, :len(TYPES)].argmax(1)
    return dict(acc_6class=float(accuracy_score(Y, pred)),
                macroF1_6class=float(f1_score(Y, pred, average='macro', labels=list(range(len(CLS_NAMES))), zero_division=0)),
                acc_5types=float(accuracy_score(Y[m], pred5)),
                macroF1_5types=float(f1_score(Y[m], pred5, average='macro', labels=list(range(len(TYPES))), zero_division=0)))

def build_classifier():
    base = keras.applications.EfficientNetV2S(include_top=False, weights='imagenet',
                                              input_shape=(CLS_IMG, CLS_IMG, 3), include_preprocessing=True)
    inp = keras.Input((CLS_IMG, CLS_IMG, 3))
    x = base(inp, training=False)
    x = keras.layers.GlobalAveragePooling2D()(x)
    x = keras.layers.Dropout(0.4)(x)
    out = keras.layers.Dense(len(CLS_NAMES), activation='softmax', dtype='float32')(x)
    return keras.Model(inp, out, name='acne_type_effnetv2s_v2'), base

def make_optimizer(lr):
    opt = keras.optimizers.AdamW(learning_rate=lr, weight_decay=0.05, clipnorm=2.0)
    opt.exclude_from_weight_decay(var_names=['bias', 'gamma', 'beta', 'bn', 'normalization'])
    return opt

val_ds_new = make_eval_ds(va_p, CLS_IMG)

class BestF1(keras.callbacks.Callback):
    def __init__(self):
        super().__init__(); self.best, self.bad = -1.0, 0
    def on_epoch_end(self, epoch, logs=None):
        mt = cls_metrics(predict_probs(self.model, val_ds_new, tta=False), va_y)
        print(f" — val acc5 {mt['acc_5types']:.3f} F1-5 {mt['macroF1_5types']:.3f} acc6 {mt['acc_6class']:.3f}")
        if mt['macroF1_6class'] > self.best:
            self.best, self.bad = mt['macroF1_6class'], 0
            self.model.save(CLS_CKPT); print('   ✔ saved best model')
        else:
            self.bad += 1
            if self.bad >= CLS_PATIENCE:
                print('   early stop'); self.model.stop_training = True

if not CLS_DONE.exists():
    t0 = time.time()
    loss = keras.losses.CategoricalCrossentropy(label_smoothing=0.1)
    cb = BestF1()
    with strategy.scope():
        clf, base = build_classifier()
        base.trainable = False
        clf.compile(optimizer=make_optimizer(CLS_LR_HEAD), loss=loss)
    clf.fit(train_ds, steps_per_epoch=STEPS, epochs=CLS_WARM_EPOCHS, callbacks=[cb], verbose=2)
    with strategy.scope():
        base.trainable = True
        sched = keras.optimizers.schedules.CosineDecay(
            initial_learning_rate=1e-6, warmup_target=CLS_LR_BACKBONE, warmup_steps=STEPS,
            decay_steps=max(1, (CLS_EPOCHS - CLS_WARM_EPOCHS - 1) * STEPS), alpha=0.01)
        clf.compile(optimizer=make_optimizer(sched), loss=loss)
    if not clf.stop_training:
        clf.fit(train_ds, steps_per_epoch=STEPS, initial_epoch=CLS_WARM_EPOCHS, epochs=CLS_EPOCHS,
                callbacks=[cb], verbose=2)
    CLS_DONE.write_text('ok')
    print(f'Stage B training time: {(time.time() - t0) / 3600:.2f} h')
    del clf

# ---- compare: new classifier, old Way 1 classifier, and both together (ensemble) ----
CLASSIFIERS = {'v2': (keras.models.load_model(CLS_CKPT, compile=False), CLS_IMG)}
if OLD_CLS:
    try:
        old = keras.models.load_model(OLD_CLS, compile=False)
        CLASSIFIERS['way1'] = (old, int(old.input_shape[1]))
    except Exception as e:
        print('⚠️  Could not load the old classifier:', e)

def probs_for(names, paths):
    return np.mean([predict_probs(CLASSIFIERS[n][0], make_eval_ds(paths, CLASSIFIERS[n][1])) for n in names], 0)

options = [['v2']] + ([['way1'], ['v2', 'way1']] if 'way1' in CLASSIFIERS else [])
val_scores = {'+'.join(o): cls_metrics(probs_for(o, va_p), va_y)['macroF1_6class'] for o in options}
print('VAL macro-F1 per classifier option:', {k: round(v, 4) for k, v in val_scores.items()})
CLS_USE = max(val_scores, key=val_scores.get).split('+')
print('-> using:', CLS_USE)

P_te = probs_for(CLS_USE, te_p)
CLS_METRICS = cls_metrics(P_te, te_y)
print('Stage B v2 TEST:', json.dumps(CLS_METRICS, indent=2))
print(classification_report(te_y, P_te.argmax(1), labels=list(range(len(CLS_NAMES))),
                            target_names=CLS_NAMES, digits=3, zero_division=0))
fig, ax = plt.subplots(figsize=(7, 6))
ConfusionMatrixDisplay(confusion_matrix(te_y, P_te.argmax(1), labels=list(range(len(CLS_NAMES))), normalize='true'),
                       display_labels=CLS_NAMES).plot(ax=ax, cmap='Blues', values_format='.2f', xticks_rotation=45)
ax.set_title('Stage B v2 — spot type (test, normalised)'); plt.tight_layout()
plt.savefig(OUT / 'confusion_matrix_stageB_v2.png', dpi=200); plt.show()

# %%
# 9) Full pipeline on VAL (choose zoom level + confidence) and TEST: % error, type present, and SPOTS FOUND
def classify_crops(img, B, names):
    crops, keep = [], []
    for k, (x1, y1, x2, y2) in enumerate(B):
        c = make_crop(img, (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1))
        if c is not None:
            crops.append(cv2.cvtColor(c, cv2.COLOR_BGR2RGB)); keep.append(k)
    if not crops:
        return np.array(keep, int), np.zeros((0, len(CLS_NAMES)), np.float32)
    P = []
    for s in range(0, len(crops), CLS_CHUNK):
        x0 = tf.convert_to_tensor(np.stack(crops[s:s + CLS_CHUNK]), tf.float32)
        ps = []
        for n in names:
            m, size = CLASSIFIERS[n]
            x = tf.image.resize(x0, [size, size])
            ps.append(((m(x, training=False) + m(tf.image.flip_left_right(x), training=False)) / 2).numpy())
        P.append(np.mean(ps, 0))
    return np.array(keep, int), np.concatenate(P).astype(np.float32)

def raw_spots(detector, img, grids, imgsz, names):
    B, C = detect_spots(detector, img, grids=grids, imgsz=imgsz, conf_floor=min(CONF_GRID))
    keep, P = classify_crops(img, B, names)
    return B[keep], C[keep], P

def percentages(counts):
    tot = sum(counts.values())
    if tot == 0: return {t: 0 for t in TYPES}
    raw = {t: 100 * counts[t] / tot for t in TYPES}
    out = {t: int(math.floor(v)) for t, v in raw.items()}
    for t in sorted(TYPES, key=lambda t: raw[t] - out[t], reverse=True)[:100 - sum(out.values())]:
        out[t] += 1
    return out

def keep_mask(C, P, conf):
    lab = P.argmax(1) if len(P) else np.zeros(0, int)
    return (C >= conf) & (lab != BG_IDX), lab

def iou(a, b):
    iw = min(a[2], b[2]) - max(a[0], b[0]); ih = min(a[3], b[3]) - max(a[1], b[1])
    if iw <= 0 or ih <= 0: return 0.0
    inter = iw * ih
    return inter / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter)

def collect(split, detector, grids, imgsz, names):
    rows = []
    for r in records:
        if (r.get('split') == split and r['role'] == 'typed' and r['boxes']
                and all(b[0] in TYPES for b in r['boxes'])):
            img = cv2.imread(r['path'])
            if img is None: continue
            H, W = img.shape[:2]
            rows.append(([b[0] for b in r['boxes']], boxes_px(r, W, H), *raw_spots(detector, img, grids, imgsz, names)))
    return rows

def evaluate(rows, conf):
    errs, pres = [], []
    n_gt, found, named = Counter(), Counter(), Counter()
    n_pred = n_pred_ok = 0
    for gt_t, gt_b, B, C, P in rows:
        m, lab = keep_mask(C, P, conf)
        pc = {t: int(((lab == i) & m).sum()) for i, t in enumerate(TYPES)}
        gc = {t: gt_t.count(t) for t in TYPES}
        tp, tg = sum(pc.values()), sum(gc.values())
        errs.append([abs((100 * pc[t] / tp if tp else 0) - 100 * gc[t] / tg) for t in TYPES])
        pres.append([(pc[t] > 0) == (gc[t] > 0) for t in TYPES])
        # spot matching (strongest detection first)
        used_gt = set(); idx = np.where(m)[0]; idx = idx[np.argsort(-C[idx])]
        for t in gt_t: n_gt[t] += 1
        n_pred += len(idx)
        for d in idx:
            best, bj = MATCH_IOU, None
            for j, g in enumerate(gt_b):
                if j in used_gt: continue
                v = iou(B[d], g)
                if v >= best: best, bj = v, j
            if bj is not None:
                used_gt.add(bj); n_pred_ok += 1; found[gt_t[bj]] += 1
                if TYPES[lab[d]] == gt_t[bj]: named[gt_t[bj]] += 1
    errs, pres = np.array(errs), np.array(pres)
    G = sum(n_gt.values())
    rec, prec = sum(found.values()) / max(G, 1), n_pred_ok / max(n_pred, 1)
    return dict(pct_MAE=float(errs.mean()), pct_MAE_per_type=dict(zip(TYPES, errs.mean(0).round(2).tolist())),
                presence_acc=float(pres.mean()), presence_acc_per_type=dict(zip(TYPES, pres.mean(0).round(3).tolist())),
                spots_found=rec, spots_found_and_named=sum(named.values()) / max(G, 1),
                spot_precision=prec, spot_F1=2 * prec * rec / max(prec + rec, 1e-9),
                found_per_type={t: round(found[t] / max(n_gt[t], 1), 3) for t in TYPES},
                found_and_named_per_type={t: round(named[t] / max(n_gt[t], 1), 3) for t in TYPES},
                real_spots_per_type=dict(n_gt))

CONF_GRID = [round(float(x), 2) for x in np.arange(0.10, 0.65, 0.05)]
tune = []
for grids in GRID_OPTIONS:
    rows = collect('val', det, grids, DET_IMGSZ, CLS_USE)
    for c in CONF_GRID:
        e = evaluate(rows, c)
        tune.append(dict(grids=str(grids), conf=c, spot_F1=round(e['spot_F1'], 4),
                         found_and_named=round(e['spots_found_and_named'], 4), pct_MAE=round(e['pct_MAE'], 2)))
tune = pd.DataFrame(tune)
print(tune.sort_values('spot_F1', ascending=False).head(12).to_string(index=False))
best_row = tune.sort_values(['spot_F1', 'pct_MAE'], ascending=[False, True]).iloc[0]
BEST_GRIDS, BEST_CONF = tuple(int(g) for g in best_row['grids'].strip('()').split(',') if g.strip()), float(best_row['conf'])
print(f'-> chosen on VAL: zoom grids {BEST_GRIDS}, detector confidence {BEST_CONF}')

PIPE_METRICS = evaluate(collect('test', det, BEST_GRIDS, DET_IMGSZ, CLS_USE), BEST_CONF)
print('\nWAY 1 v2 — FULL PIPELINE TEST:', json.dumps(PIPE_METRICS, indent=2))

OLD_PIPE = None
if OLD_DET and 'way1' in CLASSIFIERS:          # the old Way 1 pipeline on the SAME photos, same scoring
    OLD_PIPE = evaluate(collect('test', YOLO(str(OLD_DET)), (1,), 640, ['way1']), 0.30)
    print('\nWAY 1 (old) — FULL PIPELINE TEST:', json.dumps(OLD_PIPE, indent=2))

# %%
# 10) Comparison table + save everything
def g(d, k, scale=1.0):
    return round(d[k] * scale, 2) if d and k in d else None

old_det = OLD_DET_METRICS or {'mAP50': WAY1['mAP50']}
old_pipe = OLD_PIPE or {'pct_MAE': WAY1['pct_MAE'], 'presence_acc': WAY1['presence_acc']}
rows = [
    ('Detector mAP50 % (higher = better)',             g(old_det, 'mAP50', 100),        g(DET_METRICS, 'mAP50', 100)),
    ('Detector recall %',                              g(OLD_DET_METRICS, 'recall', 100), g(DET_METRICS, 'recall', 100)),
    ('Spot type accuracy % (Stage B)',                 round(WAY1['stageB_acc5'] * 100, 2), g(CLS_METRICS, 'acc_5types', 100)),
    ('Spots found % (of all real spots)',              g(OLD_PIPE, 'spots_found', 100),  g(PIPE_METRICS, 'spots_found', 100)),
    ('Spots found AND named correctly %',              g(OLD_PIPE, 'spots_found_and_named', 100), g(PIPE_METRICS, 'spots_found_and_named', 100)),
    ('Overall % error (lower = better)',               g(old_pipe, 'pct_MAE'),          g(PIPE_METRICS, 'pct_MAE')),
    ('"Type present" accuracy %',                      g(old_pipe, 'presence_acc', 100), g(PIPE_METRICS, 'presence_acc', 100)),
]
for t in TYPES:
    rows.append((f'{t}: found & named %',
                 round(OLD_PIPE['found_and_named_per_type'][t] * 100, 1) if OLD_PIPE else None,
                 round(PIPE_METRICS['found_and_named_per_type'][t] * 100, 1)))
cmp = pd.DataFrame(rows, columns=['Metric', 'Way 1 (old)', 'Way 1 v2 (new)'])
print(cmp.to_string(index=False))
print('\n(empty = upload the old Way 1 model files to get this number on the same photos)')
cmp.to_csv(OUT / 'way1_vs_way1v2.csv', index=False)
tune.to_csv(OUT / 'val_tuning.csv', index=False)

shutil.copy2(DET_BEST, OUT / 'acne_detector_v2.pt')
json.dump(dict(det_file='acne_detector_v2.pt', det_imgsz=DET_IMGSZ, det_conf=BEST_CONF, zoom_grids=list(BEST_GRIDS),
               tile_frac={str(k): v for k, v in TILE_FRAC.items()}, det_iou=0.5,
               classifiers=[dict(name=n, file='acne_type_classifier_v2.keras' if n == 'v2' else 'acne_type_classifier.keras',
                                 img_size=CLASSIFIERS[n][1]) for n in CLS_USE],
               crop_pad=CROP_PAD, min_crop=MIN_CROP, types=TYPES, classes=CLS_NAMES, input='RGB float32 0..255'),
          open(OUT / 'way1_v2_config.json', 'w'), indent=2)
json.dump(dict(stageA_test=DET_METRICS, stageA_way1_test=OLD_DET_METRICS, stageB_test=CLS_METRICS,
               pipeline_test=PIPE_METRICS, pipeline_way1_test=OLD_PIPE, chosen_grids=list(BEST_GRIDS),
               chosen_conf=BEST_CONF, classifiers_used=CLS_USE), open(OUT / 'way1_v2_results.json', 'w'), indent=2)
# zip only the useful files (not the whole runs folder with every epoch)
import zipfile
with zipfile.ZipFile('/kaggle/working/way1_v2_results.zip', 'w', zipfile.ZIP_DEFLATED) as z:
    for p in OUT.iterdir():
        if p.is_file():
            z.write(p, p.name)
    for p in (DET_RUN).glob('*.png'):
        z.write(p, f'stageA_plots/{p.name}')
    if (DET_RUN / 'results.csv').exists():
        z.write(DET_RUN / 'results.csv', 'stageA_plots/results.csv')
print('\nSaved:', sorted(p.name for p in OUT.iterdir() if p.is_file()))
print('Download /kaggle/working/way1_v2_results.zip from the Output tab.')

# %%
# 11) Try your own photos (upload them as a Kaggle Dataset with + Add Input, then run this cell)
#     The face is found with YuNet, made a standard size, then checked with the zoom tiles.
import urllib.request
YUNET = '/kaggle/working/face_detection_yunet_2023mar.onnx'
if not os.path.exists(YUNET):
    urllib.request.urlretrieve('https://github.com/opencv/opencv_zoo/raw/main/models/'
                               'face_detection_yunet/face_detection_yunet_2023mar.onnx', YUNET)
FACE_SIDE = 1024        # the face crop is resized to this size before checking (like the training photos)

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
    face_std = cv2.resize(face, (round(fw * s), round(fh * s)),
                          interpolation=cv2.INTER_CUBIC if s > 1 else cv2.INTER_AREA)
    B, C, P = raw_spots(det, face_std, BEST_GRIDS, DET_IMGSZ, CLS_USE)
    m, lab = keep_mask(C, P, BEST_CONF)
    counts = {t: int(((lab == i) & m).sum()) for i, t in enumerate(TYPES)}
    total = sum(counts.values())
    res = dict(faceFound=found, faceSize=f'{fw}x{fh}px', totalSpots=total, counts=counts,
               typePercentages=percentages(counts))
    if total:
        top = max(TYPES, key=lambda t: (counts[t], t == 'Cyst'))
        res.update(acneType=top, severity=SEVERITY[top], cystFlag=counts['Cyst'] > 0,
                   confidence=round(float(P[m].max(1).mean()), 3))
    else:
        res.update(acneType=None, severity=None, cystFlag=False, message='No acne detected')
    if min(fh, fw) < 400:
        small = 'Face is small in this photo: take a closer, sharper photo for a reliable result'
        res['message'] = f"{res['message']} | {small}" if 'message' in res else small
    return face_std, (B[m], lab[m]), res

COLORS = {'Blackheads': (40, 40, 40), 'Cyst': (180, 0, 180), 'Papules': (0, 0, 255),
          'Pustules': (0, 200, 255), 'Whiteheads': (255, 255, 255)}
photos = [p for p in sorted(glob.glob('/kaggle/input/**/*', recursive=True)) if Path(p).suffix.lower() in IMG_EXT]
print(len(photos), 'photos found in /kaggle/input')
for p in photos[:30]:
    face, spots, res = analyze_photo(p)
    if face is None:
        print(p, res); continue
    vis = face.copy()
    for (x1, y1, x2, y2), l in zip(*spots):          # boxes only for checking here — the app shows only %
        cv2.rectangle(vis, (int(x1), int(y1)), (int(x2), int(y2)), COLORS[TYPES[l]], 2)
    fig, (a, b) = plt.subplots(1, 2, figsize=(12, 5), gridspec_kw={'width_ratios': [1.2, 1]})
    a.imshow(cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)); a.axis('off'); a.set_title(Path(p).name)
    bars = b.barh(TYPES, [res['typePercentages'][t] for t in TYPES], color='#4C78A8')
    b.bar_label(bars, labels=[f"{res['typePercentages'][t]}% ({res['counts'][t]})" for t in TYPES], padding=4)
    b.set_xlim(0, 120); b.invert_yaxis(); b.set_title(f"{res['totalSpots']} spots | main: {res['acneType']}")
    plt.tight_layout(); plt.show()
    print(json.dumps(res, indent=2))
