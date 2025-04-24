# VideoFramesSceneExtractor

A Python toolset for extracting key frames from videos based on scene detection. This repository contains two scripts:
- **simple.py**: Basic implementation for quick scene extraction
- **advanced.py**: Feature-rich implementation with configurable options and optimizations

## Overview

Both scripts analyze videos to detect scene changes and extract representative frames from each scene. They use PySceneDetect for scene detection and OpenCV for frame extraction and processing.

## Requirements

- Python 3.6+
- OpenCV (`cv2`)
- PySceneDetect
- NumPy (for advanced.py)
- tqdm (for advanced.py progress bars)

Install dependencies with:

```
pip install opencv-python scenedetect numpy tqdm
```

## Directory Structure

```
VideoFramesSceneExtractor/
├── videos/                  # Place input MP4 videos here
├── output/
│   ├── simple/              # Output from simple.py
│   │   ├── video_name_1/    # One folder per video
│   │   │   ├── 0.jpg        # One image per scene
│   │   │   ├── 1.jpg
│   │   │   └── ...
│   │   └── ...
│   └── advanced/            # Output from advanced.py
│       └── ...
├── simple.py                # Basic implementation
└── advanced.py              # Advanced implementation
```

## Simple Implementation (simple.py)

### Features

- Straightforward implementation with minimal configuration
- Uses ContentDetector algorithm for scene detection
- Extracts the middle frame from each detected scene

### How It Works

1. Scans the `videos/` directory for MP4 files
2. For each video:
   - Creates an output directory at `output/simple/<video_name>/`
   - Performs scene detection using PySceneDetect's ContentDetector
   - For each detected scene, calculates the middle frame
   - Extracts and saves these frames as sequential JPG files (0.jpg, 1.jpg, etc.)

### Usage

```
python simple.py
```

## Advanced Implementation (advanced.py)

### Features

- Multiple scene detection algorithms (Content, Threshold, Histogram)
- Intelligent frame selection (picks the sharpest frame in each scene)
- Fallback mechanism if no scenes are detected
- Parallel processing for faster execution
- Progress bars for visual feedback
- Comprehensive logging
- Command-line configuration options

### How It Works

1. Parses command-line arguments for customization
2. Scans the `videos/` directory for MP4 files
3. For each video (processed in parallel):
   - Creates an output directory
   - Performs scene detection using the selected detector and parameters
   - For each scene, analyzes all frames to find the sharpest one using Laplacian variance
   - If no scenes are detected, falls back to extracting the video's middle frame
   - Saves extracted frames as sequential JPG files

### Frame Sharpness Analysis

The advanced script uses the variance of the Laplacian to determine frame sharpness. This is a common technique in computer vision for measuring focus quality. Higher variance indicates a sharper image.

### Command-Line Options

```
python advanced.py [options]

Options:
  --detector {content,threshold,histogram}
                        Which PySceneDetect detector to use (default: content)
  --threshold THRESHOLD
                        Sensitivity threshold (lower = more scenes) (default: 30.0)
  --min-scene-len MIN_SCENE_LEN
                        Minimum number of frames per scene (default: 1)
  --workers WORKERS     Number of parallel worker processes (default: CPU count)
  --output-dir OUTPUT_DIR
                        Base folder where per-video subfolders will be created (default: output)
```

### Usage Examples

Basic usage with defaults:
```
python advanced.py
```

Using histogram detector with custom threshold:
```
python advanced.py --detector histogram --threshold 20.0
```

Limiting CPU usage and specifying output directory:
```
python advanced.py --workers 2 --output-dir custom_frames
```

## Comparison

| Feature | simple.py | advanced.py |
|---------|-----------|-------------|
| Scene detection | Content detector only | Content, Threshold, or Histogram |
| Frame selection | Middle frame | Sharpest frame (using Laplacian) |
| Fallback mechanism | No | Yes (extracts mid-point if no scenes) |
| Parallel processing | No | Yes |
| Progress visualization | No | Yes (via tqdm) |
| Logging | Basic | Comprehensive |
| Configuration | Fixed | Command-line arguments |
| Processing speed | Slower | Faster with parallel workers |

## Technical Notes

- Both scripts require a `videos` directory in the same location as the script
- Output directory structure is automatically created
- For the advanced script, detector sensitivity can be tuned with the `--threshold` parameter (lower values create more scenes)