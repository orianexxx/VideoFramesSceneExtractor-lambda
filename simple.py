#!/usr/bin/env python3

"""
Script to extract the most significant frames (one per detected scene) from all MP4 videos in a "videos" folder.
Uses PySceneDetect for scene detection and OpenCV for frame extraction.
Outputs images for each video under an "output/simple/<video_name>" directory, named 0.jpg, 1.jpg, ...
"""
import os
import cv2
from scenedetect import VideoManager, SceneManager
from scenedetect.detectors import ContentDetector

def extract_key_frames(video_path, output_dir):
    # Prepare output directory for this video
    video_name = os.path.splitext(os.path.basename(video_path))[0]
    video_output_dir = os.path.join(output_dir, video_name)
    os.makedirs(video_output_dir, exist_ok=True)
    # Create video & scene managers
    video_manager = VideoManager([video_path])
    scene_manager = SceneManager()
    scene_manager.add_detector(ContentDetector())  # Add content detector algorithm
    # Start video manager and perform scene detection
    video_manager.start()
    scene_manager.detect_scenes(frame_source=video_manager)
    # Get list of detected scenes as (start, end) timecodes
    base_timecode = video_manager.get_base_timecode()
    scene_list = scene_manager.get_scene_list(base_timecode)
    # Open video with OpenCV for frame extraction
    cap = cv2.VideoCapture(video_path)
    frame_indices = []
    for start_time, end_time in scene_list:
        # Calculate midpoint frame index for each scene
        start_frame = start_time.get_frames()
        end_frame = end_time.get_frames()
        mid_frame = (start_frame + end_frame) // 2
        frame_indices.append(mid_frame)
    # Extract and save frames
    for idx, frame_no in enumerate(frame_indices):
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
        ret, frame = cap.read()
        if not ret:
            print(f"Warning: Could not read frame {frame_no} from {video_path}")
            continue
        output_path = os.path.join(video_output_dir, f"{idx}.jpg")
        cv2.imwrite(output_path, frame)
    # Release resources
    cap.release()
    video_manager.release()


def main():
    input_dir = 'videos'
    output_dir = 'output/simple'
    os.makedirs(output_dir, exist_ok=True)
    for filename in os.listdir(input_dir):
        if not filename.lower().endswith('.mp4'):
            continue
        video_path = os.path.join(input_dir, filename)
        print(f"Processing {video_path}...")
        extract_key_frames(video_path, output_dir)
    print("Done extracting key frames.")


if __name__ == '__main__':
    main()
