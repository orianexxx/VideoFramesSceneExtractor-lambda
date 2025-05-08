import os
import json
import tempfile
import shutil
import logging
import time
import boto3
import botocore
import cv2
import random
from botocore.exceptions import ClientError
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Tuple, Optional, Dict, Any
from scenedetect import open_video, SceneManager
from scenedetect.detectors import ContentDetector
from supabase import create_client
from botocore.exceptions import ClientError
from concurrent.futures import ThreadPoolExecutor, as_completed
from logging import LoggerAdapter, Filter, StreamHandler, Formatter
from dotenv import load_dotenv
load_dotenv()

# ─── Configuration ───────────────────────────────────────────────────────────
AWS_REGION         = os.getenv('AWS_REGION', 'us-east-1')
S3_BUCKET_VIDEOS   = os.getenv('S3_BUCKET_VIDEOS', 'oriane-contents')
S3_BUCKET_FRAMES   = os.getenv('S3_BUCKET_FRAMES', 'oriane-contents')
S3_RETRIES         = int(os.getenv('S3_RETRIES', '3'))
S3_RETRY_DELAY     = int(os.getenv('S3_RETRY_DELAY', '1000'))   # ms
S3_CONNECT_TIMEOUT = int(os.getenv('S3_CONNECT_TIMEOUT', '10'))   # s
S3_READ_TIMEOUT    = int(os.getenv('S3_READ_TIMEOUT', '60'))      # s
S3_UPLOAD_THREADS  = int(os.getenv('S3_UPLOAD_THREADS', '4'))

SUPABASE_URL       = os.getenv('SUPABASE_URL')
SUPABASE_KEY       = os.getenv('SUPABASE_KEY')

MIN_FRAMES         = int(os.getenv('MIN_FRAMES', '3'))
SCENE_THRESHOLD    = float(os.getenv('SCENE_THRESHOLD', '27.0'))

CONCURRENCY_LIMIT  = int(os.getenv('CONCURRENCY_LIMIT', '2'))
MIN_REMAINING_MS   = int(os.getenv('MIN_REMAINING_MS', '60000'))

DEBUG       = os.getenv('DEBUG', 'true').lower()      == 'true'
DEBUG_DEEP  = os.getenv('DEBUG_DEEP', 'false').lower() == 'true'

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
# Default: show only INFO+ if DEBUG; show DEBUG+ if DEBUG_DEEP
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

def update_supabase_download_status(code: str) -> None:
    log = get_logger(code)
    try:
        supabase.table('insta_content') \
                .update({'is_downloaded': False}) \
                .eq('code', code) \
                .execute()
        store_supabase_extraction_error(code, "Not downloaded and set to False")
        log.info("⚠️ Marked is_downloaded=False")
    except Exception as e:
        log.error(f"❌ Error marking download status: {e}")

def store_supabase_extraction_error(code: str, msg: str) -> None:
    log = get_logger(code)
    try:
        supabase.table('extraction_errors') \
                .insert({'code': code, 'error': msg}) \
                .execute()
        log.info("📝 Recorded extraction error")
    except Exception as e:
        log.error(f"❌ Error recording extraction error: {e}")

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
        err = e.response['Error']['Code']
        if err in ('404', 'NoSuchKey'):
            return False
        # Any other error (5xx, permission, timeouts…) bubble up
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
            log.error(f"Attempt {attempt} to download s3://{S3_BUCKET_VIDEOS}/{key} failed: {e}")
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            if attempt < S3_RETRIES:
                time.sleep(S3_RETRY_DELAY / 1000.0)
    log.error(f"❌ All download attempts failed for s3://{S3_BUCKET_VIDEOS}/{key}")
    return None

def upload_frames(local_paths: List[str], platform: str, code: str) -> bool:
    """
    Upload a list of frame file paths to S3 under the given platform/code prefix.
    Records any upload errors to Supabase via store_supabase_extraction_error.
    Returns True if all uploads succeed, False as soon as any upload fails.
    """
    log = get_logger(code)
    def _upload(path: str) -> bool:
        name = os.path.basename(path)
        key = f"{platform}/{code}/frames/{name}"
        backoff = 1.0
        # Ensure the file exists and is non-empty
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            msg = f"Local frame missing or empty: {path}"
            log.error(f"❌ {msg}")
            store_supabase_extraction_error(code, msg)
            return False
        for attempt in range(1, S3_RETRIES + 1):
            try:
                s3_client.upload_file(path, S3_BUCKET_FRAMES, key)
                os.remove(path)
                log.info(f"🚀 Uploaded {key} on attempt {attempt}")
                return True
            except ClientError as e:
                error_code = e.response['Error']['Code']
                error_msg  = e.response['Error']['Message']
                msg = f"S3 upload error ({error_code}): {error_msg} on attempt {attempt}"
                log.error(f"Attempt {attempt} failed for {key}: {error_code} – {error_msg}")
                store_supabase_extraction_error(code, msg)
            except Exception as e:
                msg = f"Upload exception ({type(e).__name__}): {e} on attempt {attempt}"
                log.error(f"Attempt {attempt} failed for {key}: {e}")
                store_supabase_extraction_error(code, msg)
            # Exponential backoff with jitter
            if attempt < S3_RETRIES:
                sleep_time = backoff + random.uniform(0, 0.1 * backoff)
                log.info(f"Waiting {sleep_time:.2f}s before retrying upload of {key}")
                time.sleep(sleep_time)
                backoff *= 2
        # All retries exhausted
        final_msg = f"All {S3_RETRIES} upload attempts failed for {key}"
        log.error(f"❌ {final_msg}")
        store_supabase_extraction_error(code, final_msg)
        return False
    # Upload frames in parallel, but abort early on any failure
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

def extract_key_frames(video_path: str, out_dir: str, context, code: str) -> List[str]:
    log = get_logger()
    if context and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
        log.warning("⚠️ Low remaining time, aborting extraction")
        return []
    try:
      scenes = detect_scenes(video_path)
      log.debug(f"[deep] detected {len(scenes)} scenes")
      cap   = cv2.VideoCapture(video_path)
      total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
      log.debug(f"[deep] total frames in video: {total}")
      indices = [(s.get_frames() + e.get_frames()) // 2 for s, e in scenes]
      if len(indices) < MIN_FRAMES:
          step     = total // (MIN_FRAMES + 1)
          fallback = [i * step for i in range(1, MIN_FRAMES + 1)]
          indices  = sorted(set(indices + fallback))
          log.debug(f"[deep] using fallback frame indices: {indices}")
      os.makedirs(out_dir, exist_ok=True)
      saved = []
      for idx, frm in enumerate(indices):
          cap.set(cv2.CAP_PROP_POS_FRAMES, frm)
          ret, frame = cap.read()
          if not ret:
              log.warning(f"⚠️ Frame {frm} unreadable")
              continue
          path = os.path.join(out_dir, f"{idx}.jpg")
          cv2.imwrite(path, frame)
          saved.append(path)
      cap.release()
      log.info(f"🖼️ Extracted {len(saved)} frames")
      return saved
    except Exception as e:
        msg = f"Frame‐extraction error: {type(e).__name__}: {e}"
        log.error(f"❌ {msg}")
        store_supabase_extraction_error(code, msg)
        return []

# ─── Record Processing ───────────────────────────────────────────────────────

def process_record(record: Dict[str, Any], context) -> Dict[str, Any]:
    try:
        body     = json.loads(record.get('body', '{}'))
        code     = body['shortcode']
        platform = body['platform']
        log      = get_logger(code)
    except Exception:
        return {'status': 'error', 'message': 'Invalid record body'}
    # 1) Does the video exist
    try:
        exists = s3_video_exists(platform, code)
    except Exception as e:
        log.error(f"Transient S3 head_object error: {e}")
        return {'status': 'skipped', 'shortcode': code, 'message': 'S3 check error'}
    if not exists:
        log.info("❌ Video really missing; marking is_downloaded=False")
        # only overwrite if it was previously True
        supabase.table('insta_content') \
               .update({'is_downloaded': False}) \
               .eq('code', code) \
               .eq('is_downloaded', True) \
               .execute()
        return {'status': 'skipped', 'shortcode': code, 'message': 'Not found'}
    # 2) Now safe to download (object definitely exists)
    video_path = download_video(platform, code)
    if not video_path:
        log.error("❌ download_file failed (but object exists); skipping update")
        return {'status': 'skipped', 'shortcode': code, 'message': 'Download error'}
    # 3) Proceed with your existing flow
    log.info("ℹ️ Processing record")
    if context and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
        log.warning("⚠️ Low time, skipping record")
        return {'status': 'skipped', 'shortcode': code, 'message': 'Lambda timeout buffer'}
    downloaded, extracted = fetch_video_info(code)
    if not downloaded:
        store_supabase_extraction_error(code, "Not downloaded")
        return {'status': 'skipped', 'shortcode': code, 'message': 'Not downloaded'}
    if extracted:
        return {'status': 'skipped', 'shortcode': code, 'message': 'Already extracted'}
    tmp_dir = tempfile.mkdtemp()
    try:
        frames = extract_key_frames(video_path, tmp_dir, context, code)
        if not frames:
            raise RuntimeError("No frames extracted")
        if not upload_frames(frames, platform, code):
            raise RuntimeError("Upload failure")
        update_supabase_extracted(code, len(frames))
        return {'status': 'extracted', 'shortcode': code, 'frames': len(frames)}
    except Exception as e:
        store_supabase_extraction_error(code, str(e))
        return {'status': 'error', 'shortcode': code, 'message': str(e)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        try: os.remove(video_path)
        except: pass

# ─── Lambda Entry Point ─────────────────────────────────────────────────────

def lambda_handler(event, context):
    records = event.get('Records', [])
    results = []
    with ThreadPoolExecutor(max_workers=CONCURRENCY_LIMIT) as executor:
        futures = [executor.submit(process_record, rec, context) for rec in records]
        for f in as_completed(futures):
            results.append(f.result())
    return {'status': 'completed', 'results': results}
