# 1) Content detector, very sensitive cuts, single‐frame scenes
python advanced.py \
  --detector content \
  --threshold 1.0 \
  --min-scene-len 1 \
  --workers 1 \
  --output-dir output_content

# 2) Threshold detector, medium sensitivity, longer scenes
python advanced.py \
  --detector threshold \
  --threshold 5.0 \
  --min-scene-len 10 \
  --workers 1 \
  --output-dir output_threshold

# 3) Histogram detector, catching fades/dissolves
python advanced.py \
  --detector histogram \
  --threshold 0.5 \
  --min-scene-len 1 \
  --workers 1 \
  --output-dir output_histogram
