#!/usr/bin/env bun

import { promises as fs } from "fs";
import path from "path";
import { spawn } from "bun";
import sharp from "sharp";
import ffprobeStatic from "ffprobe-static";
import { glob } from "glob";

// ─── Config ──────────────────────────────────────────────────────────────────
const INPUT_DIR = "cropped_videos2";
const OUTPUT_DIR = "output/cropped_12";
const MIN_FRAMES = 4;
const THRESHOLD = 0.12;
const FFMPEG = "ffmpeg";
const FFPROBE = ffprobeStatic.path;

// ─── Helpers ─────────────────────────────────────────────────────────────────

/** Returns true if the JPEG at imagePath is a uniform solid color */
async function isBlankFrame(imagePath: string): Promise<boolean> {
  const { data, info } = await sharp(imagePath)
    .raw()
    .toBuffer({ resolveWithObject: true });

  const channels = info.channels;
  for (let i = channels; i < data.length; i++) {
    if (data[i] !== data[i % channels]) return false;
  }
  return true;
}

/** Probe fps and frame count via ffprobe */
async function probeVideo(videoPath: string) {
  const args = [
    "-v", "error",
    "-select_streams", "v:0",
    "-show_entries", "stream=avg_frame_rate,nb_frames",
    "-of", "json",
    videoPath,
  ];

  // Spawn with stdout piped
  const proc = spawn({
    cmd: [FFPROBE, ...args],
    stdout: "pipe",
    stderr: "inherit",
  });

  // Read all text from the ReadableStream
  const jsonText = await new Response(proc.stdout).text();
  await proc.exited;

  const parsed = JSON.parse(jsonText);
  const stream = parsed.streams[0] || {};
  const avgFrameRate: string = stream.avg_frame_rate || "25/1";
  const nbFrames: string = stream.nb_frames || "0";

  const [num, den] = avgFrameRate.split("/").map(Number);
  const fps = den ? num / den : 25;
  const total = parseInt(nbFrames, 10) || 0;
  return { fps, total };
}

/** Run ffmpeg scene-detect and return [(jpgPath, framePts),…] */
async function ffmpegExtractWithPts(
  videoPath: string,
  outDir: string,
  threshold: number
): Promise<Array<[string, number]>> {
  await fs.mkdir(outDir, { recursive: true });
  const pattern = path.join(outDir, "%d.jpg");
  const args = [
    "-hide_banner", "-loglevel", "error",
    "-i", videoPath,
    "-vf", `select='gt(scene,${threshold})'`,
    "-vsync", "vfr",
    "-frame_pts", "1",
    "-q:v", "2",
    pattern,
  ];

  const proc = spawn({
    cmd: [FFMPEG, ...args],
    stdout: "ignore",
    stderr: "inherit",
  });
  const code = await proc.exited;
  if (code !== 0) throw new Error(`ffmpeg exited with code ${code}`);

  const entries: Array<[string, number]> = [];
  for (const file of await glob(path.join(outDir, "*.jpg"))) {
    const pts = parseInt(path.basename(file, ".jpg"), 10);
    entries.push([file, pts]);
  }
  entries.sort((a, b) => a[1] - b[1]);
  return entries;
}

/** Fallback: sample MIN_FRAMES evenly */
async function extractFallbackFrames(
  videoPath: string,
  outDir: string,
  fps: number,
  total: number,
  startIdx: number
): Promise<number> {
  const step = Math.max(1, Math.floor(total / (MIN_FRAMES + 1)));
  let idx = startIdx;

  for (let i = 1; i <= MIN_FRAMES && idx <= MIN_FRAMES; i++) {
    const frameNo = i * step;
    const seconds = frameNo / fps;
    const outName = path.join(outDir, `${idx}_${seconds.toFixed(2)}.jpg`);

    const proc = spawn({
      cmd: [
        FFMPEG,
        "-hide_banner", "-loglevel", "error",
        "-ss", seconds.toString(),
        "-i", videoPath,
        "-frames:v", "1",
        "-q:v", "2",
        outName,
      ],
      stdout: "ignore",
      stderr: "inherit",
    });
    await proc.exited;

    if (await isBlankFrame(outName)) {
      await fs.unlink(outName);
      continue;
    }
    idx++;
  }

  return idx - 1;
}

async function processVideo(videoPath: string) {
  const base = path.basename(videoPath, path.extname(videoPath));
  const outDir = path.join(OUTPUT_DIR, base);
  console.log(`Processing ${videoPath} → ${outDir}...`);

  const { fps, total } = await probeVideo(videoPath);

  // 1) Scene-detect
  const entries = await ffmpegExtractWithPts(videoPath, outDir, THRESHOLD);
  console.log(`  FFmpeg produced ${entries.length} raw frames`);

  // 2) Filter & rename
  let idx = 1;
  for (const [oldPath, framePts] of entries) {
    const seconds = framePts / fps;
    if (await isBlankFrame(oldPath)) {
      await fs.unlink(oldPath);
      continue;
    }
    const newName = `${idx}_${seconds.toFixed(2)}.jpg`;
    await fs.rename(oldPath, path.join(outDir, newName));
    idx++;
  }

  // 3) Fallback if too few
  if (idx <= MIN_FRAMES) {
    console.log(`  << fallback to time-based sampling >>`);
    const finalCount = await extractFallbackFrames(videoPath, outDir, fps, total, idx);
    console.log(`  Total after fallback: ${finalCount} frames`);
  } else {
    console.log(`  Done with ${idx - 1} frames (≥${MIN_FRAMES})`);
  }
}

(async () => {
  await fs.mkdir(OUTPUT_DIR, { recursive: true });
  for (const fname of (await fs.readdir(INPUT_DIR)).sort()) {
    if (!fname.toLowerCase().endsWith(".mp4")) continue;
    await processVideo(path.join(INPUT_DIR, fname));
  }
  console.log("All done.");
})();
