import io, json, os
import numpy as np
import cv2
from fastapi import FastAPI, File, UploadFile, HTTPException
from PIL import Image, ImageOps

BASE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(BASE, "model_meta.json")) as f:
    META = json.load(f)

IMG_SIZE     = META["img_size"]
CLASS_NAMES  = META["class_names"]
SEVERITY_MAP = META["severity_map"]
CYST_THRESH  = META["cyst_threshold"]
CYST_IDX     = CLASS_NAMES.index("Cyst")
N_TTA        = 4     # 4 views keeps us under the 5s requirement
MIN_CONFIDENCE = 70.0   # below this the result is still shown, marked lowConfidence


# ---------------------------------------------------------------
# FACE DETECTORS
# ---------------------------------------------------------------
# YuNet (small CNN built into OpenCV) handles side views, tilted heads,
# beards and dim light far better than the old Haar cascades, which stay
# as a backup.
YUNET = cv2.FaceDetectorYN.create(
    os.path.join(BASE, "face_detection_yunet_2023mar.onnx"), "", (320, 320),
    score_threshold=0.6, nms_threshold=0.3, top_k=50,
)
FACE_CASCADE = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
)
PROFILE_CASCADE = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_profileface.xml"
)
EYE_CASCADE = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_eye.xml"
)
EYE_GLASSES = cv2.CascadeClassifier(
    cv2.data.haarcascades + "haarcascade_eye_tree_eyeglasses.xml"
)


# ---------------------------------------------------------------
# IMAGE VALIDATION (NFR-09)
# ---------------------------------------------------------------
def looks_like_skin(arr):
    """Fraction of pixels in the YCrCb skin-tone range (0.0 - 1.0)."""
    if arr.size == 0:
        return 0.0
    ycrcb = cv2.cvtColor(arr, cv2.COLOR_RGB2YCrCb)
    mask = cv2.inRange(
        ycrcb,
        np.array([0, 133, 77], dtype=np.uint8),
        np.array([255, 173, 127], dtype=np.uint8),
    )
    return float((mask > 0).mean())


def _yunet(arr):
    """YuNet faces as (x, y, w, h, score) in arr's pixel coordinates."""
    bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
    h, w = bgr.shape[:2]
    YUNET.setInputSize((w, h))
    _, found = YUNET.detect(bgr)
    return [] if found is None else [tuple(f[:4]) + (float(f[14]),) for f in found]


def detect_faces(arr):
    """Returns (faces, method). Each face is (x, y, w, h) clipped to the image."""
    ih, iw = arr.shape[:2]

    def clip(boxes):
        out = []
        for x, y, w, h in boxes:
            x0, y0 = max(0, int(x)), max(0, int(y))
            x1, y1 = min(iw, int(x + w)), min(ih, int(y + h))
            if x1 - x0 >= 20 and y1 - y0 >= 20:
                out.append((x0, y0, x1 - x0, y1 - y0))
        return out

    # 1) YuNet at full size, then at a smaller size (helps very close faces)
    faces = clip([f[:4] for f in _yunet(arr)])
    if faces:
        return faces, "yunet"
    scale = 320 / max(ih, iw)
    if scale < 1:
        small = cv2.resize(arr, (int(iw * scale), int(ih * scale)), interpolation=cv2.INTER_AREA)
        faces = clip([tuple(v / scale for v in f[:4]) for f in _yunet(small)])
        if faces:
            return faces, "yunet"

    # 2) Haar backup: frontal, then profile facing either way
    gray = cv2.equalizeHist(cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY))
    found = FACE_CASCADE.detectMultiScale(gray, 1.1, 5, minSize=(60, 60))
    if len(found):
        return clip(found), "face"
    found = PROFILE_CASCADE.detectMultiScale(gray, 1.1, 5, minSize=(60, 60))
    if len(found):
        return clip(found), "profile"
    found = PROFILE_CASCADE.detectMultiScale(cv2.flip(gray, 1), 1.1, 5, minSize=(60, 60))
    if len(found):
        return clip([(iw - x - w, y, w, h) for x, y, w, h in found]), "profile"
    return [], None


def validate_image(arr, faces=None, method=None):
    """A found face is enough; skin is checked inside the face box, not the
    whole photo, so white walls and clothes no longer cause a rejection."""
    if faces is None:
        faces, method = detect_faces(arr)
    skin = looks_like_skin(arr)
    details = {"skin": round(skin, 3), "faces": len(faces), "method": method}

    if faces:
        x, y, w, h = max(faces, key=lambda b: b[2] * b[3])
        face_skin = looks_like_skin(arr[y:y + h, x:x + w])
        details["face_skin"] = round(face_skin, 3)
        # Real faces score 0.55+ here; app icons or drawings YuNet mistakes
        # for faces score ~0. The low bar keeps dim or unusual lighting in.
        # Haar boxes are less reliable, so they need a bit more skin.
        if face_skin >= (0.10 if method == "yunet" else 0.15):
            return True, method, details

    # ---- no face: allow close-ups of the affected skin ----
    if skin < 0.20:
        return False, "no_skin", details

    gray = cv2.equalizeHist(cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY))
    eyes = EYE_CASCADE.detectMultiScale(gray, 1.1, 8, minSize=(25, 25))
    if len(eyes) == 0:
        eyes = EYE_GLASSES.detectMultiScale(gray, 1.1, 8, minSize=(25, 25))
    details["eyes"] = len(eyes)
    if len(eyes) >= 1:
        return True, "eyes", details

    # close-up with no landmarks — needs a high skin fraction
    if skin >= 0.45:
        return True, "skin_closeup", details

    return False, "insufficient", details

# ---------------------------------------------------------------
# MODEL
# ---------------------------------------------------------------
# Server uses the small LiteRT runtime (fits Render free 512 MB);
# locally it falls back to TensorFlow's built-in TFLite interpreter.
try:
    from ai_edge_litert.interpreter import Interpreter
except ImportError:
    import tensorflow as tf
    Interpreter = tf.lite.Interpreter

print("Loading model...")
interpreter = Interpreter(
    model_path=os.path.join(BASE, "acne_type_model_fp16.tflite"),
    # Render free has 0.1 CPU but reports the host's cores; more threads just fight.
    num_threads=int(os.environ.get("TFLITE_THREADS") or os.cpu_count() or 1),
)
interpreter.allocate_tensors()
IN_IDX  = interpreter.get_input_details()[0]["index"]
OUT_IDX = interpreter.get_output_details()[0]["index"]
print("Model ready. Classes:", CLASS_NAMES)


def run_model(batch: np.ndarray) -> np.ndarray:
    """Runs each image through the TFLite model (its input is batch size 1)."""
    out = []
    for img in batch:
        interpreter.set_tensor(IN_IDX, img[None].astype(np.float32))
        interpreter.invoke()
        out.append(interpreter.get_tensor(OUT_IDX)[0].copy())
    return np.stack(out)

app = FastAPI(title="AcneCare AI — Inference Service")


def preprocess(image_bytes: bytes):
    """Returns (original_for_detection, resized_for_model, faces, method)."""
    img = Image.open(io.BytesIO(image_bytes))
    # Phones save photos sideways plus a rotation tag; turn them upright first.
    img = ImageOps.exif_transpose(img).convert("RGB")

    orig = img.copy()
    orig.thumbnail((800, 800))
    orig_arr = np.array(orig, dtype=np.uint8)

    # Keep the detected face large in the model input instead of shrinking the
    # whole portrait (and its background) into a square.
    faces, method = detect_faces(orig_arr)
    if faces:
        x, y, width, height = max(faces, key=lambda box: box[2] * box[3])
        image_height, image_width = orig_arr.shape[:2]
        side = min(int(max(width, height) * 1.8), image_width, image_height)
        center_x, center_y = x + width // 2, y + height // 2
        left = max(0, min(center_x - side // 2, image_width - side))
        top = max(0, min(center_y - side // 2, image_height - side))
        model_source = Image.fromarray(orig_arr[top:top + side, left:left + side])
    else:
        model_source = img

    model_arr = np.array(model_source.resize((IMG_SIZE, IMG_SIZE)), dtype=np.float32)
    return orig_arr, model_arr, faces, method


def predict_with_tta(arr: np.ndarray):
    """Original + flip + 2 light augments, averaged."""
    views = [arr, np.fliplr(arr)]
    views.append(np.clip(arr * 1.08, 0, 255))
    views.append(np.clip(arr * 0.92, 0, 255))

    batch = np.stack(views[:N_TTA])
    return run_model(batch).mean(axis=0)


# ---------------------------------------------------------------
# ROUTES
# ---------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok", "classes": CLASS_NAMES}


@app.post("/predict")
async def predict(image: UploadFile = File(...)):
    if not image.content_type.startswith("image/"):
        raise HTTPException(400, "File must be an image")

    try:
        data = await image.read()
        orig_arr, arr, faces, method = preprocess(data)
    except Exception:
        raise HTTPException(400, "Could not read image")

    valid, signal, details = validate_image(orig_arr, faces, method)

    if not valid:
        raise HTTPException(422, {
            "code": "INVALID_IMAGE",
            "message": "We couldn't detect a face or skin in this photo. Please upload a clear, well-lit photo of your face or the affected area.",
        })

    probs = predict_with_tta(arr)

    top_idx    = int(np.argmax(probs))
    acne_type  = CLASS_NAMES[top_idx]
    confidence = float(probs[top_idx]) * 100
    severity   = SEVERITY_MAP[acne_type]
    cyst_prob = float(probs[CYST_IDX])
    cyst_flag = cyst_prob >= CYST_THRESH and top_idx != CYST_IDX
    # A mix of acne types often gives a top score of 40-65%; that is a real
    # answer, so show it and only flag it instead of rejecting the photo.
    low_confidence = confidence < MIN_CONFIDENCE

    return {
        "acneType":    acne_type,
        "severity":    severity,
        "confidence":  round(confidence, 1),
        "probs":       {c: round(float(p) * 100, 1)
                        for c, p in zip(CLASS_NAMES, probs)},
        "cystFlag":    cyst_flag,
        "cystProb":    round(cyst_prob * 100, 1),
        "validatedBy": signal,
        "lowConfidence": low_confidence,
        "note": ("Mixed or unclear result. For a more accurate scan, use a "
                 "well-lit, close-up photo of the affected skin.") if low_confidence else None,
    }


@app.post("/debug-face")
async def debug_face(image: UploadFile = File(...)):
    data = await image.read()
    orig_arr, _, faces, method = preprocess(data)
    valid, signal, details = validate_image(orig_arr, faces, method)
    ih, iw = orig_arr.shape[:2]
    return {
        "image_size": [int(iw), int(ih)],
        "valid":      valid,
        "passed_via": signal,
        "details":    details,
    }
#py -m uvicorn main:app --port 8000 --reload
