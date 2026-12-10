# %% [markdown]
# # Acne Care AI — Way 2: EfficientNet only (Kaggle · TensorFlow/Keras)
#
# **One model.** EfficientNetV2-S looks at the whole face photo once and directly predicts the
# **percentage of each acne type** (Blackheads, Cyst, Papules, Pustules, Whiteheads).
# A type that isn't present is shown as **0 %**.
#
# How it learns: for every training photo we already know the real share of each type from its labels
# (e.g. 12 blackheads + 8 papules → 60 % / 40 %). The model learns to predict those shares
# (*label distribution learning*, the idea used by the ACNE04 authors, Wu et al. ICCV 2019).
#
# At the end it is compared with **Way 1 (YOLO + EfficientNet)** on the **same test photos**.
#
# ### Kaggle setup (once)
# 1. **Settings → Accelerator → GPU T4 x2**
# 2. **Settings → Environment Preferences / right panel → Internet → On**
# 3. **Add-ons → Secrets → Add secret** `ROBOFLOW_API_KEY` = your Roboflow key, and tick it for this notebook.
# 4. *(Optional, recommended)* Upload `split_manifest_v2.json` from your Google Drive
#    (`MyDrive/acne_phase1/`) as a private Kaggle Dataset and add it with **+ Add Input**.
#    Then Way 2 uses *exactly* the same train/val/test split as Way 1. Without it, the split is rebuilt
#    with the same code + seed, which gives the same split as long as the Roboflow dataset versions are the same.
# 5. **Run All**. Results are saved in `/kaggle/working/way2/` — download them from the **Output** panel
#    (or use **Save Version** so Kaggle keeps them).

# %%
# 0) GPU check + installs (TensorFlow is already installed on Kaggle)
!nvidia-smi --query-gpu=name,memory.total --format=csv
%pip install -q roboflow imagehash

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

OUT     = Path('/kaggle/working/way2')     # everything you keep goes here
RAW_DIR = Path('/kaggle/working/raw')      # downloaded datasets
for p in (OUT, RAW_DIR):
    p.mkdir(parents=True, exist_ok=True)

SEED = 42
random.seed(SEED); np.random.seed(SEED)

# Same datasets and roles as Way 1 (so the split is identical)
DATASETS = [
    dict(name='ewu', workspace='east-west-university-dhaka-bangladesh', project='acne-detection-olqno',
         version=None, role='typed', required=True),
    dict(name='acne04', workspace='andrei-dore-5lz05', project='acne04',
         version=1, role='acne_only', required=True),
    dict(name='acne04_small', workspace='detection-used', project='acne04-lc88b',
         version=1, role='typed', required=False),
]
TYPES     = ['Blackheads', 'Cyst', 'Papules', 'Pustules', 'Whiteheads']
SEVERITY  = {'Blackheads': 'Mild', 'Whiteheads': 'Mild',
             'Papules': 'Moderate', 'Pustules': 'Moderate', 'Cyst': 'Severe'}
VAL_FRAC, TEST_FRAC, PHASH_DIST = 0.15, 0.10, 5
GENERIC_ACNE = {'fore', 'acne', 'object', 'acne vulgaris'}

# Way 2 model settings
IMG          = 512      # whole-photo input size (try 640 for tiny spots; slower)
BATCH        = 16       # global batch (split across the 2 T4 GPUs)
EPOCHS       = 35
WARM_EPOCHS  = 2        # head-only epochs before unfreezing EfficientNet
LR_HEAD      = 1e-3
LR_BACKBONE  = 1e-4
PATIENCE     = 8
DEDUP_TRAIN  = False    # True = drop Roboflow's augmented copies from train (fewer but unique photos)

# Way 1 results (full pipeline, test set) — for the comparison table at the end
WAY1 = dict(pct_MAE=13.70,
            pct_MAE_per_type={'Blackheads': 7.37, 'Cyst': 12.93, 'Papules': 23.49, 'Pustules': 13.44, 'Whiteheads': 11.25},
            presence_acc=0.823,
            presence_acc_per_type={'Blackheads': 0.895, 'Cyst': 0.868, 'Papules': 0.746, 'Pustules': 0.833, 'Whiteheads': 0.772})
print('Output folder:', OUT)

# %%
# 2) Download datasets from Roboflow (YOLOv8 format — we only read the labels to get type percentages)
from roboflow import Roboflow
import getpass

RF_KEY = None
try:
    from kaggle_secrets import UserSecretsClient
    RF_KEY = UserSecretsClient().get_secret('ROBOFLOW_API_KEY')
except Exception:
    pass
if not RF_KEY:
    RF_KEY = getpass.getpass('Roboflow API key (hidden): ')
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
# 3) Same leak-free split as Way 1 (uploaded manifest if available, otherwise rebuilt with the same code)
import imagehash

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

uploaded = sorted(glob.glob('/kaggle/input/**/split_manifest_v2.json', recursive=True))
if uploaded:
    records = json.load(open(uploaded[0]))
    for r in records:
        r['path'] = r['path'].replace('/content/work/raw', str(RAW_DIR))
    print('✅ Using the SAME split as Way 1 (uploaded manifest):', uploaded[0])
else:
    records = build_manifest()
    print('Rebuilt the split with the same code + seed as Way 1 (upload split_manifest_v2.json to be 100 % sure).')
json.dump(records, open(OUT / 'split_manifest_v2.json', 'w'))
missing = sum(not os.path.exists(r['path']) for r in records if r.get('split'))
if missing:
    print(f'⚠️  {missing} images from the manifest are missing (a Roboflow dataset version may have changed).')

# ---- Way 2 data: one target per photo = share of each type ----
def type_share(r):
    """Share of each type in a photo, or None if the true % is unknown."""
    if r['role'] != 'typed' or not r['boxes']:
        return None
    if any(b[0] not in TYPES for b in r['boxes']):       # photo has untyped spots -> true % unknown
        return None
    c = np.array([sum(b[0] == t for b in r['boxes']) for t in TYPES], np.float32)
    return c / c.sum()

data = {s: [] for s in ('train', 'val', 'test')}
seen = set()
for r in records:
    s = r.get('split')
    if not s or not os.path.exists(r['path']):
        continue
    share = type_share(r)
    if share is None:
        continue
    if s == 'train' and DEDUP_TRAIN:
        if r['key'] in seen: continue
        seen.add(r['key'])
    data[s].append((r['path'], share))

for s in ('train', 'val', 'test'):
    Y = np.stack([d for _, d in data[s]])
    print(f"{s:5s}: {len(data[s]):5d} photos | average share  " +
          '  '.join(f'{t[:5]} {v*100:4.1f}%' for t, v in zip(TYPES, Y.mean(0))) +
          f" | photos with each type present: " + ' '.join(str(int(x)) for x in (Y > 0).sum(0)))
print('\nWay 1 was tested on 114 photos. Way 2 test photos:', len(data['test']),
      '(should also be 114 for a like-for-like comparison)')

# %%
# 4) Build the model (EfficientNetV2-S, both GPUs)
import tensorflow as tf
from tensorflow import keras
from sklearn.metrics import mean_absolute_error

keras.utils.set_random_seed(SEED)
keras.mixed_precision.set_global_policy('mixed_float16')
strategy = tf.distribute.MirroredStrategy()
print('TensorFlow', tf.__version__, '| Keras', keras.__version__, '| GPUs used:', strategy.num_replicas_in_sync)
AUTOTUNE = tf.data.AUTOTUNE

def load(path):
    img = tf.io.decode_image(tf.io.read_file(path), channels=3, expand_animations=False)
    return tf.image.resize(tf.cast(img, tf.float32), [IMG, IMG])        # raw 0..255 RGB

def augment(img):
    # small random zoom (keeps almost the whole face, so the type shares stay valid)
    s = tf.random.uniform([], 0.85, 1.0)
    size = tf.cast(s * IMG, tf.int32)
    img = tf.image.resize(tf.image.random_crop(img, [size, size, 3]), [IMG, IMG])
    img = tf.image.random_flip_left_right(img)
    x = img / 255.0
    x = tf.image.random_brightness(x, 0.2)
    x = tf.image.random_contrast(x, 0.8, 1.2)
    x = tf.image.random_saturation(x, 0.85, 1.15)
    x = tf.image.random_hue(x, 0.02)                   # small: colour separates pustules from papules
    return tf.clip_by_value(x, 0.0, 1.0) * 255.0

def make_ds(items, train):
    paths = [p for p, _ in items]
    ys = np.stack([d for _, d in items]).astype('float32')
    ds = tf.data.Dataset.from_tensor_slices((paths, ys))
    if train:
        ds = ds.shuffle(len(items), seed=SEED, reshuffle_each_iteration=True)
        ds = ds.map(lambda p, y: (augment(load(p)), y), num_parallel_calls=AUTOTUNE)
    else:
        ds = ds.map(lambda p, y: (load(p), y), num_parallel_calls=AUTOTUNE)
    return ds.batch(BATCH, drop_remainder=train).prefetch(AUTOTUNE)

train_ds, val_ds, test_ds = (make_ds(data['train'], True), make_ds(data['val'], False), make_ds(data['test'], False))
Y_val  = np.stack([d for _, d in data['val']])
Y_test = np.stack([d for _, d in data['test']])
STEPS  = max(1, len(data['train']) // BATCH)

def build_model():
    base = keras.applications.EfficientNetV2S(include_top=False, weights='imagenet',
                                              input_shape=(IMG, IMG, 3), include_preprocessing=True)
    inp = keras.Input((IMG, IMG, 3))
    x = base(inp, training=False)                     # BatchNorm in inference mode (fine-tuning best practice)
    x = keras.layers.GlobalAveragePooling2D()(x)
    x = keras.layers.Dropout(0.4)(x)
    out = keras.layers.Dense(len(TYPES), activation='softmax', dtype='float32', name='type_share')(x)
    return keras.Model(inp, out, name='way2_effnetv2s_type_share'), base

def make_optimizer(lr):
    opt = keras.optimizers.AdamW(learning_rate=lr, weight_decay=0.05, clipnorm=2.0)
    opt.exclude_from_weight_decay(var_names=['bias', 'gamma', 'beta', 'bn', 'normalization'])
    return opt

with strategy.scope():
    model, base = build_model()
print(model.count_params(), 'parameters')

# %%
# 5) Train (head first, then the whole network). Best model = lowest percentage error on VAL.
CKPT = OUT / 'way2_type_share.keras'
LOSS = keras.losses.CategoricalCrossentropy()      # with soft targets = learns the type distribution

def predict_share(m, ds, tta=False):
    P = m.predict(ds, verbose=0)
    if tta:
        P = (P + m.predict(ds.map(lambda x, y: (tf.image.flip_left_right(x), y)), verbose=0)) / 2
    return P.astype('float32')

class BestMAE(keras.callbacks.Callback):
    def __init__(self):
        super().__init__(); self.best, self.bad = 1e9, 0
    def on_epoch_end(self, epoch, logs=None):
        mae = mean_absolute_error(Y_val * 100, predict_share(self.model, val_ds) * 100)
        print(f'  — val % error {mae:.2f}')
        if mae < self.best:
            self.best, self.bad = mae, 0
            self.model.save(CKPT); print('    ✔ saved best model')
        else:
            self.bad += 1
            if self.bad >= PATIENCE:
                print('    early stop'); self.model.stop_training = True

cb = BestMAE()
with strategy.scope():
    base.trainable = False
    model.compile(optimizer=make_optimizer(LR_HEAD), loss=LOSS)
model.fit(train_ds, steps_per_epoch=STEPS, epochs=WARM_EPOCHS, callbacks=[cb], verbose=2)

with strategy.scope():
    base.trainable = True
    sched = keras.optimizers.schedules.CosineDecay(
        initial_learning_rate=1e-6, warmup_target=LR_BACKBONE, warmup_steps=STEPS,
        decay_steps=max(1, (EPOCHS - WARM_EPOCHS - 1) * STEPS), alpha=0.01)
    model.compile(optimizer=make_optimizer(sched), loss=LOSS)
if not model.stop_training:
    model.fit(train_ds, steps_per_epoch=STEPS, initial_epoch=WARM_EPOCHS, epochs=EPOCHS,
              callbacks=[cb], verbose=2)

# %%
# 6) Turn predicted shares into percentages with real 0 % for absent types, tune on VAL, test on TEST
with strategy.scope():
    best = keras.models.load_model(CKPT, compile=False)

def to_percent(P, thr):
    """Types below `thr` share -> 0 %, the rest re-scaled to 100 %. Always keeps the top type."""
    Q = np.where(P >= thr, P, 0.0)
    top = np.eye(P.shape[1])[P.argmax(1)]
    s = Q.sum(1, keepdims=True)
    return np.where(s > 0, Q / np.maximum(s, 1e-9), top) * 100

def evaluate(P, Y, thr):
    Q, T = to_percent(P, thr), Y * 100
    err, pres = np.abs(Q - T), (Q > 0) == (T > 0)
    return dict(pct_MAE=float(err.mean()),
                pct_MAE_per_type=dict(zip(TYPES, err.mean(0).round(2).tolist())),
                presence_acc=float(pres.mean()),
                presence_acc_per_type=dict(zip(TYPES, pres.mean(0).round(3).tolist())),
                main_type_acc=float((Q.argmax(1) == T.argmax(1)).mean()))

P_val, P_test = predict_share(best, val_ds, tta=True), predict_share(best, test_ds, tta=True)
grid = [round(float(t), 2) for t in np.arange(0.0, 0.41, 0.02)]
scores = {t: evaluate(P_val, Y_val, t)['pct_MAE'] for t in grid}
BEST_THR = min(scores, key=scores.get)
print('VAL % error by zero-threshold:', {k: round(v, 2) for k, v in scores.items()})
print('-> chosen threshold =', BEST_THR, '(types with a smaller share are shown as 0 %)')

WAY2 = evaluate(P_test, Y_test, BEST_THR)
print('\nWAY 2 TEST:', json.dumps(WAY2, indent=2))

# %%
# 7) Way 1 vs Way 2 on the same test photos + save everything
import pandas as pd
rows = [('Overall % error (lower = better)', WAY1['pct_MAE'], WAY2['pct_MAE']),
        ('"Type present" accuracy (higher = better)', WAY1['presence_acc'] * 100, WAY2['presence_acc'] * 100)]
for t in TYPES:
    rows.append((f'{t}: % error', WAY1['pct_MAE_per_type'][t], WAY2['pct_MAE_per_type'][t]))
for t in TYPES:
    rows.append((f'{t}: present accuracy %', WAY1['presence_acc_per_type'][t] * 100, WAY2['presence_acc_per_type'][t] * 100))
cmp = pd.DataFrame(rows, columns=['Metric', 'Way 1: YOLO + EfficientNet', 'Way 2: EfficientNet only']).round(2)
print(cmp.to_string(index=False))
print(f"\nWay 2 main-type accuracy (biggest type correct): {WAY2['main_type_acc']*100:.1f}%")
cmp.to_csv(OUT / 'way1_vs_way2.csv', index=False)

json.dump(dict(img_size=IMG, zero_threshold=BEST_THR, types=TYPES, input='RGB float32 0..255, whole face',
               model_file='way2_type_share.keras'), open(OUT / 'way2_config.json', 'w'), indent=2)
json.dump(dict(way2_test=WAY2, way1_test=WAY1, test_photos=len(data['test']), chosen_threshold=BEST_THR),
          open(OUT / 'way2_results.json', 'w'), indent=2)
shutil.make_archive('/kaggle/working/way2_results', 'zip', OUT)
print('\nSaved:', sorted(p.name for p in OUT.iterdir()))
print('Download /kaggle/working/way2_results.zip from the Output panel (or Save Version).')

# %%
# 8) Try your own photos: upload them as a Kaggle Dataset (+ Add Input), then run this cell.
#    Face is cropped first (YuNet) so the input looks like the training photos.
import urllib.request
import matplotlib.pyplot as plt

YUNET = '/kaggle/working/face_detection_yunet_2023mar.onnx'
if not os.path.exists(YUNET):
    urllib.request.urlretrieve('https://github.com/opencv/opencv_zoo/raw/main/models/'
                               'face_detection_yunet/face_detection_yunet_2023mar.onnx', YUNET)

def crop_face(img):
    H, W = img.shape[:2]
    fd = cv2.FaceDetectorYN.create(YUNET, '', (W, H), 0.6)
    _, faces = fd.detect(img)
    if faces is None:
        return img, False
    x, y, w, h = max(faces, key=lambda f: f[2] * f[3])[:4]
    cx, cy, s = x + w / 2, y + h / 2, max(w, h) * 1.3
    x1, y1 = int(max(0, cx - s / 2)), int(max(0, cy - 0.6 * s))
    x2, y2 = int(min(W, cx + s / 2)), int(min(H, cy + 0.5 * s))
    return img[y1:y2, x1:x2], True

def analyze_way2(path):
    img = cv2.imread(path)
    if img is None:
        return None, {'error': 'Could not read this file as an image.'}
    face, found = crop_face(img)
    x = tf.image.resize(tf.convert_to_tensor(cv2.cvtColor(face, cv2.COLOR_BGR2RGB)[None], tf.float32), [IMG, IMG])
    p = ((best(x, training=False) + best(tf.image.flip_left_right(x), training=False)) / 2).numpy()
    pct = to_percent(p, BEST_THR)[0]
    pct_int = {t: int(round(v)) for t, v in zip(TYPES, pct)}
    top = TYPES[int(pct.argmax())]
    res = dict(faceFound=found, faceSize=f'{face.shape[1]}x{face.shape[0]}px', acneType=top,
               severity=SEVERITY[top], typePercentages=pct_int, cystFlag=pct_int['Cyst'] > 0)
    if min(face.shape[:2]) < 400:
        res['message'] = 'Face is small in this photo: take a closer photo for a reliable result'
    return face, res

photos = [p for p in sorted(glob.glob('/kaggle/input/**/*', recursive=True))
          if Path(p).suffix.lower() in IMG_EXT and 'split_manifest' not in p]
print(len(photos), 'photos found in /kaggle/input')
for p in photos[:20]:
    face, res = analyze_way2(p)
    if face is None:
        print(p, res); continue
    fig, (a, b) = plt.subplots(1, 2, figsize=(11, 4.5), gridspec_kw={'width_ratios': [1.1, 1]})
    a.imshow(cv2.cvtColor(face, cv2.COLOR_BGR2RGB)); a.axis('off'); a.set_title(Path(p).name)
    bars = b.barh(TYPES, [res['typePercentages'][t] for t in TYPES], color='#4C78A8')
    b.bar_label(bars, labels=[f"{res['typePercentages'][t]}%" for t in TYPES], padding=4)
    b.set_xlim(0, 110); b.invert_yaxis(); b.set_title(f"Way 2 | main: {res['acneType']} | {res['severity']}")
    plt.tight_layout(); plt.show()
    print(json.dumps(res, indent=2))
