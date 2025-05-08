import os
import json
import tempfile
import shutil
import logging
import time
import cv2
import random
import boto3
import botocore
from botocore.exceptions import ClientError
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Tuple, Optional, Dict, Any
from scenedetect import open_video, SceneManager
from scenedetect.detectors import ContentDetector
from supabase import create_client
from logging import LoggerAdapter, Filter, StreamHandler, Formatter
from dotenv import load_dotenv

load_dotenv()

# ─── Configuration ───────────────────────────────────────────────────────────
AWS_REGION         = os.getenv('AWS_REGION', 'us-east-1')
S3_BUCKET_VIDEOS   = os.getenv('S3_BUCKET_VIDEOS', 'oriane-contents')
S3_BUCKET_FRAMES   = os.getenv('S3_BUCKET_FRAMES', 'oriane-contents')
S3_RETRIES         = int(os.getenv('S3_RETRIES', '3'))
S3_RETRY_DELAY     = int(os.getenv('S3_RETRY_DELAY', '1000'))   # ms
S3_CONNECT_TIMEOUT = int(os.getenv('S3_CONNECT_TIMEOUT', '10'))  # s
S3_READ_TIMEOUT    = int(os.getenv('S3_READ_TIMEOUT', '60'))     # s
S3_UPLOAD_THREADS  = int(os.getenv('S3_UPLOAD_THREADS', '4'))

SUPABASE_URL       = os.getenv('SUPABASE_URL')
SUPABASE_KEY       = os.getenv('SUPABASE_KEY')

MIN_FRAMES         = int(os.getenv('MIN_FRAMES', '3'))
SCENE_THRESHOLD    = float(os.getenv('SCENE_THRESHOLD', '27.0'))

CONCURRENCY_LIMIT  = int(os.getenv('CONCURRENCY_LIMIT', '2'))
MIN_REMAINING_MS   = int(os.getenv('MIN_REMAINING_MS', '60000'))

DEBUG              = os.getenv('DEBUG', 'true').lower()      == 'true'
DEBUG_DEEP         = os.getenv('DEBUG_DEEP', 'false').lower() == 'true'

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("SUPABASE_URL and SUPABASE_KEY must be set")

# ─── Clients & Logging ────────────────────────────────────────────────────────
s3_config = botocore.config.Config(
    retries={'max_attempts': S3_RETRIES, 'mode': 'standard'},
    connect_timeout=S3_CONNECT_TIMEOUT,
    read_timeout=S3_READ_TIMEOUT
)
s3_client = boto3.client('s3', region_name=AWS_REGION, config=s3_config)
supabase  = create_client(SUPABASE_URL, SUPABASE_KEY)

root_logger = logging.getLogger()
if DEBUG_DEEP:
    root_logger.setLevel(logging.DEBUG)
elif DEBUG:
    root_logger.setLevel(logging.INFO)
else:
    root_logger.setLevel(logging.WARNING)

class ShortcodeFilter(Filter):
    def filter(self, record):
        if not hasattr(record, 'shortcode'):
            record.shortcode = '-'
        return True

handler = StreamHandler()
handler.addFilter(ShortcodeFilter())
handler.setFormatter(Formatter("%(asctime)s %(levelname)s [%(shortcode)s] %(message)s"))
root_logger.handlers = [handler]

def get_logger(shortcode: Optional[str] = None) -> LoggerAdapter:
    return LoggerAdapter(root_logger, {'shortcode': shortcode or '-'})

# ─── Supabase Helpers ─────────────────────────────────────────────────────────

def fetch_video_info(code: str) -> Tuple[bool, bool]:
    log = get_logger(code)
    try:
        resp = (
            supabase.table('insta_content')
                    .select('is_downloaded,is_extracted')
                    .eq('code', code)
                    .maybe_single()
                    .execute()
        )
        row = resp.data
        if row is None:
            log.info("❌ No record found")
            return False, False
        return bool(row.get('is_downloaded')), bool(row.get('is_extracted'))
    except Exception as e:
        log.error(f"❌ Supabase fetch error: {e}")
        return False, False

def update_supabase_extracted(code: str, frame_count: int) -> None:
    log = get_logger(code)
    try:
        supabase.table('insta_content') \
                .update({'is_extracted': True, 'frames': frame_count}) \
                .eq('code', code) \
                .execute()
        log.info(f"✅ Marked is_extracted, frames={frame_count}")
    except Exception as e:
        log.error(f"❌ Error marking extracted: {e}")

# ─── S3 Helpers ───────────────────────────────────────────────────────────────

def s3_video_exists(platform: str, code: str) -> bool:
    key = f"{platform}/{code}/video.mp4"
    try:
        s3_client.head_object(Bucket=S3_BUCKET_VIDEOS, Key=key)
        return True
    except ClientError as e:
        if e.response['Error']['Code'] in ('404', 'NoSuchKey'):
            return False
        raise

def download_video(platform: str, code: str) -> Optional[str]:
    log = get_logger(code)
    key = f"{platform}/{code}/video.mp4"
    for attempt in range(1, S3_RETRIES + 1):
        fd, tmp_path = tempfile.mkstemp(suffix='.mp4')
        os.close(fd)
        try:
            s3_client.download_file(S3_BUCKET_VIDEOS, key, tmp_path)
            log.info(f"📥 Downloaded s3://{S3_BUCKET_VIDEOS}/{key} (attempt {attempt})")
            return tmp_path
        except Exception as e:
            log.error(f"Attempt {attempt} to download failed: {e}")
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            if attempt < S3_RETRIES:
                time.sleep(S3_RETRY_DELAY / 1000.0)
    log.error(f"❌ All download attempts failed for {key}")
    return None

def upload_frames(local_paths: List[str], platform: str, code: str, record_error) -> bool:
    log = get_logger(code)

    def _upload(path: str) -> bool:
        name = os.path.basename(path)
        key  = f"{platform}/{code}/frames/{name}"
        backoff = 1.0

        if not os.path.exists(path) or os.path.getsize(path) == 0:
            msg = f"Local frame missing or empty: {path}"
            log.error(f"❌ {msg}")
            record_error(msg)
            return False

        for attempt in range(1, S3_RETRIES + 1):
            try:
                s3_client.upload_file(path, S3_BUCKET_FRAMES, key)
                os.remove(path)
                log.info(f"🚀 Uploaded {key} on attempt {attempt}")
                return True
            except ClientError as e:
                ec = e.response['Error']['Code']
                em = e.response['Error']['Message']
                msg = f"S3 upload error ({ec}): {em} on attempt {attempt}"
                log.error(f"Attempt {attempt} failed for {key}: {em}")
                record_error(msg)
            except Exception as e:
                msg = f"Upload exception ({type(e).__name__}): {e}"
                log.error(f"Attempt {attempt} failed for {key}: {e}")
                record_error(msg)

            if attempt < S3_RETRIES:
                sleep = backoff + random.uniform(0, 0.1 * backoff)
                log.info(f"Waiting {sleep:.2f}s before retry")
                time.sleep(sleep)
                backoff *= 2

        final_msg = f"All {S3_RETRIES} upload attempts failed for {key}"
        log.error(f"❌ {final_msg}")
        record_error(final_msg)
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

def extract_key_frames(
    video_path: str,
    out_dir: str,
    context,
    code: str,
    record_error
) -> List[str]:
    log = get_logger(code)

    # 1) Timeout check
    if context and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
        msg = "Aborted extraction: low remaining time"
        log.warning(f"⚠️ {msg}")
        record_error(msg)
        return []

    # 2) Open video
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        msg = f"Cannot open video: {video_path}"
        log.error(f"❌ {msg}")
        record_error(msg)
        return []

    # 3) Scene detection
    try:
        scenes = detect_scenes(video_path)
    except Exception as e:
        msg = f"Scene detection error: {type(e).__name__}: {e}"
        log.error(f"❌ {msg}")
        record_error(msg)
        cap.release()
        return []

    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    log.debug(f"[deep] total frames={total}")

    # 4) Choose indices
    indices = [(s.get_frames() + e.get_frames()) // 2 for s, e in scenes]
    if len(indices) < MIN_FRAMES:
        step = total // (MIN_FRAMES + 1)
        fallback = [i * step for i in range(1, MIN_FRAMES + 1)]
        indices = sorted(set(indices + fallback))
        log.debug(f"[deep] fallback indices={indices}")

    # 5) Extract & write
    os.makedirs(out_dir, exist_ok=True)
    saved = []

    for idx, frm in enumerate(indices):
        if frm < 0 or frm >= total:
            msg = f"Frame index out of bounds: {frm}/{total}"
            log.error(f"❌ {msg}")
            record_error(msg)
            continue

        cap.set(cv2.CAP_PROP_POS_FRAMES, frm)
        ret, frame = cap.read()
        log.debug(f"read() → ret={ret}, frame_shape={None if frame is None else frame.shape}")

        if not ret or frame is None:
            msg = f"Failed to read frame at {frm}"
            log.error(f"❌ {msg}")
            record_error(msg)
            continue

        path = os.path.join(out_dir, f"{idx}.jpg")
        wrote = cv2.imwrite(path, frame)
        if not wrote or not os.path.exists(path) or os.path.getsize(path) == 0:
            msg = f"cv2.imwrite failed at frame {frm}"
            log.error(f"❌ {msg}")
            record_error(msg)
            continue

        saved.append(path)

    cap.release()
    log.info(f"🖼️ Extracted {len(saved)} frames")
    return saved

# ─── Record Processing ───────────────────────────────────────────────────────

def process_record(record: Dict[str, Any], context) -> Dict[str, Any]:
    body = json.loads(record.get('body', '{}'))
    code = body.get('shortcode')
    log  = get_logger(code)

    # Early timeout bail-out
    if context and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
        msg = "Skipped record: low remaining time at start"
        log.warning(f"⚠️ {msg}")
        supabase.table('extraction_errors').insert([{'code': code, 'error': msg}]).execute()
        return {'status': 'skipped', 'shortcode': code, 'message': msg}

    errors: List[str] = []
    record_error = lambda m: errors.append(m)

    # 1) Verify in S3
    platform = body.get('platform')
    try:
        if not s3_video_exists(platform, code):
            msg = "Video not found in S3"
            log.info(f"❌ {msg}")
            supabase.table('insta_content') \
                   .update({'is_downloaded': False}) \
                   .eq('code', code) \
                   .eq('is_downloaded', True) \
                   .execute()
            supabase.table('extraction_errors').insert([{'code': code, 'error': msg}]).execute()
            return {'status': 'skipped', 'shortcode': code, 'message': msg}
    except Exception as e:
        msg = f"S3 head_object error: {e}"
        log.error(f"❌ {msg}")
        supabase.table('extraction_errors').insert([{'code': code, 'error': msg}]).execute()
        return {'status': 'skipped', 'shortcode': code, 'message': 'S3 check error'}

    # 2) Download
    video_path = download_video(platform, code)
    if not video_path:
        msg = "Download failed"
        log.error(f"❌ {msg}")
        supabase.table('extraction_errors').insert([{'code': code, 'error': msg}]).execute()
        return {'status': 'skipped', 'shortcode': code, 'message': msg}

    # 3) Supabase state
    downloaded, extracted = fetch_video_info(code)
    if not downloaded:
        record_error("Marked not downloaded in DB")
        # fall through—will be logged in batch
    if extracted:
        msg = "Already extracted"
        log.info(f"ℹ️ {msg}")
        shutil.rmtree(os.path.dirname(video_path), ignore_errors=True)
        os.remove(video_path)
        return {'status': 'skipped', 'shortcode': code, 'message': msg}

    # 4) Extraction + upload
    tmp_dir = tempfile.mkdtemp()
    try:
        frames = extract_key_frames(video_path, tmp_dir, context, code, record_error)
        if not frames:
            raise RuntimeError("No frames extracted")
        if not upload_frames(frames, platform, code, record_error):
            raise RuntimeError("Upload failure")
        update_supabase_extracted(code, len(frames))
        status = {'status': 'extracted', 'shortcode': code, 'frames': len(frames)}
    except Exception as e:
        record_error(str(e))
        status = {'status': 'error', 'shortcode': code, 'message': str(e)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        os.remove(video_path)

    # 5) Batch insert all errors for this run
    if errors:
        supabase.table('extraction_errors') \
                .insert([{'code': code, 'error': msg} for msg in errors]) \
                .execute()

    return status

# ─── Lambda Entry Point ─────────────────────────────────────────────────────

def lambda_handler(event, context):
    records = event.get('Records', [])
    results = []
    with ThreadPoolExecutor(max_workers=CONCURRENCY_LIMIT) as executor:
        futures = [executor.submit(process_record, rec, context) for rec in records]
        for f in as_completed(futures):
            results.append(f.result())
    return {'status': 'completed', 'results': results}
