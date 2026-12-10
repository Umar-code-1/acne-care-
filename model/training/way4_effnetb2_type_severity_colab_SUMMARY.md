# Way 4: EfficientNet-B2 type + severity (Google Colab)

**Colab notebook name:** `way4_effnetb2_type_severity_colab.ipynb`

## What it does
Trains 2 separate classifiers on a Colab T4 GPU and saves them:
- `acne_type_model.keras`: picks **one** type per image (Blackheads, Cyst, Papules, Pustules, Whiteheads)
- `acne_severity_model.keras`: Mild (L0) / Moderate (L1) / Severe (L2+L3 merged)

## Model
- EfficientNet-B2 (ImageNet), input 300×300, mixed precision
- Stage 1: head only, 4 epochs, Adam 3e-4
- Stage 2: last 80 layers unfrozen, BatchNorm kept frozen, Adam 1e-5, up to 25 epochs,
  ReduceLROnPlateau + EarlyStopping
- Best checkpoint = highest **validation macro-F1**; class weights for rare classes

## Datasets (Kaggle, via kagglehub)
| Model | Dataset | Images |
|---|---|---|
| Type | `tiswan14/acne-dataset-image` | 2778 train / 921 val / 918 test (Whiteheads only 193 train) |
| Severity | `karmagames/acne04-v2` | 1204: Mild 470, Moderate 579, Severe 155 (70/15/15 split) |

## Results so far (type model, run not finished)
| Point | Val accuracy | Val macro-F1 |
|---|---|---|
| After head training | 57.7% | 0.586 |
| Fine-tune epoch 5 / 25 | 71.4% | 0.746 |

Final TEST results: _fill in when the run finishes_
- Type test accuracy: ____  macro-F1: ____
- Severity test accuracy: ____  macro-F1: ____  Severe recall: ____

## Caveats
- Single type per image; can't be compared directly with Way 1/2/3 (those predict % of each type per face).
- Type images are mostly close-ups, but the app gets full-face photos, so real accuracy is likely lower.
- ACNE04 random split may put the same person in train and test, which can inflate severity accuracy.

## Decision
- **App type model:** Way 2 (EffNet only): 11.44% error, 87.0% type-present accuracy.
- **App severity model:** this Way 4 severity model, if its test accuracy is about 70%+ and Severe recall is OK
  (replaces the rule-based severity mapping in `model/main.py`).
- Way 3 (U-Net) goes in the report as future work (only partly trained because of the NaN issue).
