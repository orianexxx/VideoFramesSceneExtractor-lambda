import os
import json
import tempfile
import shutil
import logging
import time
from typing import List, Tuple, Optional, Dict, Any
import boto3
import botocore
import cv2
from scenedetect import open_video, SceneManager
from scenedetect.detectors import ContentDetector
from supabase import create_client, Client
from concurrent.futures import ThreadPoolExecutor, as_completed
from logging import LoggerAdapter

# ─── Configuration ─────────────────────────────────────────────────────────────

# S3
S3_BUCKET_VIDEOS     = os.getenv('S3_BUCKET_VIDEOS', 'oriane-contents')
S3_BUCKET_FRAMES     = os.getenv('S3_BUCKET_FRAMES', 'oriane-contents')
S3_RETRIES           = int(os.getenv('S3_RETRIES', '3'))
S3_RETRY_DELAY       = int(os.getenv('S3_RETRY_DELAY', '1000'))    # ms
S3_CONNECT_TIMEOUT   = int(os.getenv('S3_CONNECT_TIMEOUT', '10'))   # s
S3_READ_TIMEOUT      = int(os.getenv('S3_READ_TIMEOUT', '60'))      # s
S3_UPLOAD_THREADS    = int(os.getenv('S3_UPLOAD_THREADS', '4'))     # parallel uploads

# Supabase
SUPABASE_URL         = os.getenv('SUPABASE_URL')
SUPABASE_KEY         = os.getenv('SUPABASE_KEY')

# Extraction
MIN_FRAMES           = int(os.getenv('MIN_FRAMES', '3'))
SCENE_THRESHOLD      = float(os.getenv('SCENE_THRESHOLD', '27.0'))

# Lambda / Concurrency
CONCURRENCY_LIMIT    = int(os.getenv('CONCURRENCY_LIMIT', '2'))
MIN_REMAINING_MS     = int(os.getenv('MIN_REMAINING_MS', '60000'))   # buffer
DEBUG                = os.getenv('DEBUG', 'false').lower() == 'true'

# fail-fast if critical env vars missing
if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("SUPABASE_URL and SUPABASE_KEY must be set")

# ─── Clients & Logging ────────────────────────────────────────────────────────

# CloudWatch for custom metrics
cw_client = boto3.client('cloudwatch')

# tune S3 client timeouts & retries
s3_config = botocore.config.Config(
    retries={'max_attempts': S3_RETRIES, 'mode': 'standard'},
    connect_timeout=S3_CONNECT_TIMEOUT,
    read_timeout=S3_READ_TIMEOUT
)
s3_client = boto3.client('s3', config=s3_config)
supabase  = create_client(SUPABASE_URL, SUPABASE_KEY)

# logging setup with shortcode context
root_logger = logging.getLogger()
root_logger.setLevel(logging.DEBUG if DEBUG else logging.INFO)
handler = logging.StreamHandler()
handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)s [%(shortcode)s] %(message)s"
))
root_logger.handlers = [handler]

def get_logger(shortcode: Optional[str] = None) -> LoggerAdapter:
    return LoggerAdapter(root_logger, {'shortcode': shortcode or '-'})

# ─── Supabase Helpers ─────────────────────────────────────────────────────────

def fetch_video_info(code: str) -> bool:
    log = get_logger(code)
    try:
        resp = supabase.table('insta_content') \
            .select('is_downloaded, is_extracted') \
            .eq('code', code) \
            .maybe_single() \
            .execute()
        if resp.error:
            log.error("Supabase fetch error: %s", resp.error)
            return False
        data = resp.data or {}
        return bool(data.get('is_downloaded') and not data.get('is_extracted'))
    except Exception as e:
        log.error("Supabase fetch exception: %s", e)
        return False

def update_supabase_download_status(code: str) -> None:
    log = get_logger(code)
    try:
        supabase.table('insta_content') \
            .update({'is_downloaded': False}) \
            .eq('code', code) \
            .execute()
        log.info("Marked is_downloaded=False")
    except Exception as e:
        log.error("Error marking is_downloaded: %s", e)

def store_supabase_extraction_error(code: str, msg: str) -> None:
    log = get_logger(code)
    try:
        supabase.table('extraction_errors') \
            .insert({'code': code, 'error': msg}) \
            .execute()
        log.info("Recorded error entry")
    except Exception as e:
        log.error("Error inserting extraction_errors: %s", e)

def update_supabase_extracted(code: str, frame_count: int) -> None:
    log = get_logger(code)
    try:
        supabase.table('insta_content') \
            .update({'is_extracted': True, 'frames': frame_count}) \
            .eq('code', code) \
            .execute()
        log.info("Marked is_extracted, frames=%d", frame_count)
    except Exception as e:
        log.error("Error marking is_extracted: %s", e)

# ─── S3 Helpers ───────────────────────────────────────────────────────────────

def download_video(platform: str, code: str) -> Optional[str]:
    log = get_logger(code)
    key = f"{platform}/{code}/video.mp4"
    for attempt in range(1, S3_RETRIES + 1):
        fd, tmp_path = tempfile.mkstemp(suffix='.mp4')
        os.close(fd)
        try:
            s3_client.download_file(S3_BUCKET_VIDEOS, key, tmp_path)
            log.info("Downloaded %s (attempt %d)", key, attempt)
            return tmp_path
        except Exception as e:
            log.warning("Attempt %d/%d download failed: %s", attempt, S3_RETRIES, e)
            try: os.remove(tmp_path)
            except: pass
            if attempt < S3_RETRIES:
                time.sleep(S3_RETRY_DELAY / 1000.0)
    log.error("All %d download attempts failed for %s", S3_RETRIES, key)
    return None

def upload_frames(local_paths: List[str], platform: str, code: str) -> bool:
    log = get_logger(code)
    def _upload(path: str) -> bool:
        name = os.path.basename(path)
        key  = f"{platform}/{code}/frames/{name}"
        for attempt in range(1, S3_RETRIES + 1):
            try:
                s3_client.upload_file(path, S3_BUCKET_FRAMES, key)
                os.remove(path)
                log.debug("Uploaded %s (attempt %d)", key, attempt)
                return True
            except Exception as e:
                log.warning("Attempt %d/%d upload failed: %s", attempt, S3_RETRIES, e)
                if attempt < S3_RETRIES:
                    time.sleep(S3_RETRY_DELAY / 1000.0)
        log.error("All %d upload attempts failed for %s", S3_RETRIES, key)
        return False

    with ThreadPoolExecutor(max_workers=S3_UPLOAD_THREADS) as pool:
        futures = {pool.submit(_upload, p): p for p in local_paths}
        for f in as_completed(futures):
            if not f.result():
                return False
    return True

# ─── Frame Extraction ────────────────────────────────────────────────────────

def detect_scenes(video_path: str) -> List[Tuple[Any, Any]]:
    manager = SceneManager()
    manager.add_detector(ContentDetector(threshold=SCENE_THRESHOLD))
    manager.detect_scenes(open_video(video_path))
    return manager.get_scene_list()

def extract_key_frames(video_path: str, out_dir: str, context) -> List[str]:
    # re-check remaining time before heavy work
    log = get_logger()
    if context and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
        log.warning("Insufficient time before extraction, aborting")
        return []
    scenes = detect_scenes(video_path)
    cap    = cv2.VideoCapture(video_path)
    total  = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    indices = [(s.get_frames() + e.get_frames()) // 2 for s, e in scenes]
    if len(indices) < MIN_FRAMES:
        step     = total // (MIN_FRAMES + 1)
        fallback = [i * step for i in range(1, MIN_FRAMES + 1)]
        combined = sorted(set(indices + fallback))
        indices  = combined if len(combined) >= MIN_FRAMES else fallback
    os.makedirs(out_dir, exist_ok=True)
    saved = []
    for idx, frm in enumerate(indices):
        cap.set(cv2.CAP_PROP_POS_FRAMES, frm)
        ret, frame = cap.read()
        if not ret:
            log.warning("Frame %d unreadable", frm)
            continue
        path = os.path.join(out_dir, f"{idx}.jpg")
        cv2.imwrite(path, frame)
        saved.append(path)
    cap.release()
    log.info("Extracted %d frames", len(saved))
    # push a CloudWatch metric for frames extracted
    try:
        cw_client.put_metric_data(
            Namespace='VideoSceneExtract',
            MetricData=[{
                'MetricName': 'SceneFramesExtracted',
                'Value': len(saved),
                'Dimensions': [{'Name': 'Shortcode', 'Value': get_logger().extra['shortcode']}]
            }]
        )
    except Exception as e:
        log.warning("Failed to send CW metric: %s", e)
    return saved

# ─── Record Processing ───────────────────────────────────────────────────────

def process_record(record: Dict[str, Any], context) -> Dict[str, Any]:
    log = get_logger()
    try:
        body     = json.loads(record.get('body', '{}'))
        code     = body['shortcode']
        platform = body['platform']
        log = get_logger(code)
    except Exception:
        return {'status': 'error', 'message': 'Invalid record body'}
    if context and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
        log.warning("Low remaining time, skipping record")
        return {'status': 'skipped', 'shortcode': code, 'message': 'Lambda timeout buffer'}
    if not fetch_video_info(code):
        return {'status': 'skipped', 'shortcode': code, 'message': 'Not due'}
    video_path = download_video(platform, code)
    if not video_path:
        update_supabase_download_status(code)
        return {'status': 'skipped', 'shortcode': code, 'message': 'Video missing'}
    tmp_dir = tempfile.mkdtemp()
    try:
        frames = extract_key_frames(video_path, tmp_dir, context)
        if not frames:
            raise RuntimeError("No frames extracted")
        if not upload_frames(frames, platform, code):
            raise RuntimeError("Upload failure")
        update_supabase_extracted(code, len(frames))
        return {'status': 'extracted', 'shortcode': code, 'frames': len(frames)}
    except Exception as e:
        store_supabase_extraction_error(code, str(e))
        # push error metric
        try:
            cw_client.put_metric_data(
                Namespace='VideoExtract',
                MetricData=[{
                    'MetricName': 'ExtractionErrors',
                    'Value': 1,
                    'Dimensions': [{'Name': 'Shortcode', 'Value': code}]
                }]
            )
        except Exception:
            log.debug("CW error metric failed")
        return {'status': 'error', 'shortcode': code, 'message': str(e)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        try:
            os.remove(video_path)
        except:
            pass

# ─── Lambda Entry Point ─────────────────────────────────────────────────────

def handler(event, context):
    records = event.get('Records', [])
    results = []
    with ThreadPoolExecutor(max_workers=CONCURRENCY_LIMIT) as executor:
        futures = [executor.submit(process_record, rec, context) for rec in records]
        for f in as_completed(futures):
            results.append(f.result())
    return {'status': 'completed', 'results': results}
