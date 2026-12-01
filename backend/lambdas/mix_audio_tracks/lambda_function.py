"""Mix DVI narration into the video and write the AD delivery files. Requires FFmpeg layer.

Outputs for one run (``<run>`` is ``<video_id>-<UTC timestamp>``):

* ``final/<run>.mp4``: the video with narration mixed into the programme audio
  (unchanged from earlier versions; the Viewer plays this file).
* ``deliverables/<run>/``:
    - ``ad-script.vtt``: AD script as WebVTT (for ``<track kind="descriptions">``)
    - ``ad-script.dapt.ttml``: AD script as a W3C DAPT As-recorded Script
    - ``ad-stem.wav``: narration only on silence, programme length
      (48 kHz, 24-bit, mono), at the same gain as in the mix
    - ``mix-r128.wav``: programme audio plus narration, normalised to
      EBU R128 (-23 LUFS integrated, -1 dBTP) with two-pass loudnorm
      (48 kHz, 24-bit, original channel layout)
    - ``manifest.json``: language, voice, files, structure checks and the
      measured loudness of the delivered mix
"""
import json
import os
import re
import subprocess
from datetime import datetime, timezone

import boto3

import ad_formats
import loudness

s3 = boto3.client("s3")
FFMPEG_PATH = "/opt/bin/ffmpeg"
FFPROBE_PATH = "/opt/bin/ffprobe"

VIDEO_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,127}$")

# Gain applied to the narration clips in the mix and in the AD stem.
NARRATION_GAIN = 1.5

STEM_FILENAME = "ad-stem.wav"
CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".vtt": "text/vtt; charset=utf-8",
    ".ttml": "application/ttml+xml; charset=utf-8",
    ".wav": "audio/wav",
    ".json": "application/json",
}


def run_ffmpeg(command):
    # Safe: constant binary (FFMPEG_PATH), list-form args with shell=False (no shell
    # interpretation); paths are derived from a VIDEO_ID_PATTERN-validated video_id.
    result = subprocess.run(command, capture_output=True, text=True)  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    if result.returncode != 0:
        raise Exception(f"FFmpeg failed: {result.stderr[-3000:]}")
    return result


def probe_duration(path):
    """Programme duration in seconds from the container (ffprobe)."""
    # Safe: constant binary, list-form args, shell=False, validated path.
    result = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [FFPROBE_PATH, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", path],
        capture_output=True, text=True,
    )
    try:
        return float(result.stdout.strip())
    except ValueError:
        return None


def narration_filters(audio_files):
    """Filter-graph parts that delay each clip (input i+1) to its start time."""
    parts = []
    for i, audio in enumerate(audio_files):
        delay_ms = int(audio["start"] * 1000)
        parts.append(f"[{i+1}:a]adelay={delay_ms}|{delay_ms},volume={NARRATION_GAIN}[a{i}]")
    return parts


def mix_command(local_video, audio_files, output_args, base_filter="", duration="longest"):
    """FFmpeg command mixing programme audio [0:a] (optionally filtered) with the clips."""
    parts = narration_filters(audio_files)
    base_label = "[0:a]"
    if base_filter:
        parts.append(f"[0:a]{base_filter}[base]")
        base_label = "[base]"
    inputs = base_label + "".join(f"[a{i}]" for i in range(len(audio_files)))
    parts.append(
        f"{inputs}amix=inputs={len(audio_files) + 1}:duration={duration}:normalize=0[aout]"
    )
    command = [FFMPEG_PATH, "-hide_banner", "-i", local_video]
    for audio in audio_files:
        command.extend(["-i", audio["local_path"]])
    command.extend(["-filter_complex", ";".join(parts)])
    command.extend(output_args)
    return command


def upload(local_path, bucket, key):
    ext = os.path.splitext(key)[1]
    s3.upload_file(
        local_path, bucket, key,
        ExtraArgs={"ContentType": CONTENT_TYPES.get(ext, "application/octet-stream")},
    )


def put_text(bucket, key, text):
    ext = os.path.splitext(key)[1]
    s3.put_object(
        Bucket=bucket, Key=key, Body=text.encode("utf-8"),
        ContentType=CONTENT_TYPES.get(ext, "text/plain; charset=utf-8"),
    )


def disclosure_text(voice_id, engine, language_code):
    return (
        "Audio description narration in this file is spoken by a synthetic voice "
        f"(Amazon Polly {voice_id}, {engine} engine, {language_code}). "
        "The narration text is machine-generated and should be reviewed before publication."
    )


def lambda_handler(event, context):
    video_id = event["video_id"]
    bucket = event["bucket"]

    if not VIDEO_ID_PATTERN.match(video_id):
        raise ValueError(f"Invalid video_id format: {video_id!r}")

    # Download original video
    video_key = f"input/{video_id}.mp4"
    local_video = f"/tmp/{video_id}.mp4"
    s3.download_file(bucket, video_key, local_video)

    # Get audio metadata
    audio_meta_key = f"audio/{video_id}/audio-metadata.json"
    audio_obj = s3.get_object(Bucket=bucket, Key=audio_meta_key)
    audio_meta = json.loads(audio_obj["Body"].read())
    audio_files = audio_meta["audio_files"]

    language = event.get("language") or {}
    language_code = language.get("language_code") or audio_meta.get("language_code") or "en-US"
    voice_id = audio_meta.get("voice_id") or language.get("voice_id", "")
    engine = audio_meta.get("engine_used", "")

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_name = f"{video_id}-{timestamp}"
    output_path = f"/tmp/{video_id}_final.mp4"
    stem_path = f"/tmp/{video_id}_ad_stem.wav"
    mix_wav_path = f"/tmp/{video_id}_mix.wav"
    mix_r128_path = f"/tmp/{video_id}_mix_r128.wav"
    temp_files = [local_video, output_path, stem_path, mix_wav_path, mix_r128_path]

    programme_duration = probe_duration(local_video)

    if not audio_files:
        # No DVI audio — just copy original
        run_ffmpeg([
            FFMPEG_PATH, "-i", local_video,
            "-c", "copy", "-movflags", "+faststart",
            "-y", output_path,
        ])
    else:
        # Download all DVI audio files
        for audio in audio_files:
            local_path = f"/tmp/dvi_{audio['index']:03d}.mp3"
            s3.download_file(bucket, audio["audio_key"], local_path)
            audio["local_path"] = local_path
            temp_files.append(local_path)

        # 1. Mixed MP4 (as before): delay each clip and overlay it onto the
        # programme audio with amix normalize=0 (no automatic level changes).
        run_ffmpeg(mix_command(local_video, audio_files, [
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart",
            "-y", output_path,
        ]))

    final_key = f"final/{run_name}.mp4"
    upload(output_path, bucket, final_key)

    deliverables_prefix = f"deliverables/{run_name}/"
    files = {"mixed_video": final_key}
    manifest = {
        "video_id": video_id,
        "run": run_name,
        "created_utc": timestamp,
        "programme_duration_seconds": programme_duration,
        "language_code": language_code,
        "voice_id": voice_id,
        "polly_engine": engine,
        "synthetic_voice": True,
        "disclosure": disclosure_text(voice_id, engine, language_code),
        "narration_gain": NARRATION_GAIN,
        "files": files,
    }

    if audio_files:
        # 2. AD script as WebVTT and DAPT.
        events = ad_formats.build_events(audio_files, programme_duration)
        disclosure = manifest["disclosure"]
        vtt = ad_formats.build_webvtt(events, disclosure)
        dapt = ad_formats.build_dapt(events, language_code, STEM_FILENAME, disclosure)
        manifest["checks"] = {
            "webvtt_errors": ad_formats.validate_webvtt(vtt),
            "dapt_errors": ad_formats.validate_dapt(dapt),
            "events": len(events),
        }
        put_text(bucket, deliverables_prefix + "ad-script.vtt", vtt)
        put_text(bucket, deliverables_prefix + "ad-script.dapt.ttml", dapt)
        files["ad_script_webvtt"] = deliverables_prefix + "ad-script.vtt"
        files["ad_script_dapt"] = deliverables_prefix + "ad-script.dapt.ttml"

        # 3. AD-only stem: the programme audio muted to silence provides the
        # exact programme length and timing base; duration=first ends the
        # stem with the programme.
        run_ffmpeg(mix_command(
            local_video, audio_files,
            ["-map", "[aout]", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s24le", "-y", stem_path],
            base_filter="volume=0", duration="first",
        ))
        upload(stem_path, bucket, deliverables_prefix + STEM_FILENAME)
        files["ad_stem"] = deliverables_prefix + STEM_FILENAME

        # 4. Mixed programme audio rendered losslessly, then normalised to
        # EBU R128 with two-pass loudnorm.
        run_ffmpeg(mix_command(
            local_video, audio_files,
            # 32-bit float so peaks above full scale survive until loudnorm.
            ["-map", "[aout]", "-ar", "48000", "-c:a", "pcm_f32le", "-y", mix_wav_path],
        ))
        manifest["loudness"] = loudness.normalise(FFMPEG_PATH, mix_wav_path, mix_r128_path)
        upload(mix_r128_path, bucket, deliverables_prefix + "mix-r128.wav")
        files["mix_r128"] = deliverables_prefix + "mix-r128.wav"

    files["manifest"] = deliverables_prefix + "manifest.json"
    put_text(bucket, files["manifest"], json.dumps(manifest, indent=2, ensure_ascii=False))

    # Cleanup
    for path in temp_files:
        if os.path.exists(path):
            os.remove(path)

    return {
        "statusCode": 200,
        "video_id": video_id,
        "bucket": bucket,
        "final_video": f"s3://{bucket}/{final_key}",
        "deliverables_prefix": f"s3://{bucket}/{deliverables_prefix}",
        "loudness": manifest.get("loudness", {}).get("output"),
        "checks": manifest.get("checks"),
    }
