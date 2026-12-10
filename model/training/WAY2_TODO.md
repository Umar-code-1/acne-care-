# Way 2 — to-do queue

Current best model (512 px, batch 16, BestMain checkpoint, threshold 0.22), 114 leak-free test photos:
**11.05 % type-share error · 86.8 % presence · 73.7 % main type · 80.7 % severity**

## Queue (do later, in this order)

1. **Download / keep the best model** — `way2_results.zip` from the Kaggle Output (Save Version).
2. **Face / skin check** (no retraining) — reject photos with no face and skin ratio < 25 %
   (YCrCb rule). Fixes: LinkedIn banner got "Papules 54 %, Cyst 46 %".
3. **Severity = worst type with ≥ 20 % share** (no retraining) instead of the main type.
   Fixes: Whiteheads 56 % + Papules 44 % shown as "Mild"; a hidden cyst under papules.
   ```python
   ORDER = {'Mild': 0, 'Moderate': 1, 'Severe': 2}
   present = [t for t in TYPES if pct_int[t] >= 20]
   severity = max((SEVERITY[t] for t in present), key=ORDER.get)
   ```
4. **Per-type zero thresholds** (no retraining) — stops small pustule shares being cut to 0 %.
4b. **Honest confidence %** (no retraining) — map the gap between the top-2 raw shares to how often
   the main type was right on VAL; save `conf_x`/`conf_y` in `way2_config.json`; cell 8 shows `confidence`.
5. **Average 3 models** — retrain with `TRAIN_SEED` = 42, 7, 123 (keep `SEED` = 42 for the split).
6. **Face-part crops + tiswan14 (train only, max 3 copies per photo)** — better on cheek close-ups.
7. **Acne present? check** — so clear skin, acne marks and open pores give "No active acne".
8. **Put Way 2 on the website** — replace the old tiswan14 model in `model/main.py`.
9. **Report** — results, 640 px experiment, leakage case study, test-photo findings, limitations.

## Known limitations (for the report)
- No "no acne" check: clear skin / marks / pores get forced into an acne type.
- Small secondary types cut to 0 % by the threshold.
- Severity ignores the amount of acne (very extensive acne still "Moderate").
- No input check yet: non-skin images still get acne types (fix = item 2).
