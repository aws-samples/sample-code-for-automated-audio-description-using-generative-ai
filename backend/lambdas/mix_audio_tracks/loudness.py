"""EBU R128 loudness normalisation with FFmpeg's loudnorm filter (two pass).

Target: EBU R128 programme loudness of -23 LUFS integrated with a maximum true
peak of -1 dBTP (EBU R 128, https://tech.ebu.ch/publications/r128; measurement
per ITU-R BS.1770).

Pass 1 measures the input. Pass 2 applies loudnorm with the measured values and
``linear=true``, so the whole programme gets one gain change and its dynamics
are preserved. loudnorm itself falls back to dynamic mode when one linear gain
cannot meet both targets (when the gain needed would push the true peak above
-1 dBTP, or when the measured loudness range is above the LRA target); the mode
used is reported as ``normalization_type``. A
third, measure-only pass reads the loudness of the delivered file so the
reported figures describe the output, not the filter's prediction.
"""
import json
import re
import subprocess

TARGET_I = -23.0
TARGET_TP = -1.0
# loudnorm's LRA target. EBU R128 does not set a target LRA. loudnorm only
# uses linear mode when the measured LRA is at or below this target, and in
# dynamic mode it compresses the programme towards it. 50 LU is the filter's
# maximum, so only the true-peak limit can force dynamic mode. (With 20 LU, a
# film trailer measuring 20.3 LU was compressed in dynamic mode.)
TARGET_LRA = 50.0


def _run(cmd):
    # Safe: constant FFmpeg path from the caller, list-form args, shell=False;
    # file paths are derived from a VIDEO_ID_PATTERN-validated video_id.
    result = subprocess.run(cmd, capture_output=True, text=True)  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg failed: {result.stderr[-2000:]}")
    return result.stderr


def _last_json_block(stderr):
    """loudnorm prints its JSON report as the last {...} block on stderr."""
    blocks = re.findall(r"\{[^{}]*\}", stderr, flags=re.S)
    if not blocks:
        raise RuntimeError(f"loudnorm printed no JSON report: {stderr[-1000:]}")
    return json.loads(blocks[-1])


def measure(ffmpeg, path):
    """Measure integrated loudness, true peak and loudness range of `path`."""
    stderr = _run([
        ffmpeg, "-hide_banner", "-nostats", "-i", path,
        "-af", f"loudnorm=I={TARGET_I}:TP={TARGET_TP}:LRA={TARGET_LRA}:print_format=json",
        "-f", "null", "-",
    ])
    report = _last_json_block(stderr)
    return {
        "integrated_lufs": float(report["input_i"]),
        "true_peak_dbtp": float(report["input_tp"]),
        "loudness_range_lu": float(report["input_lra"]),
        "threshold_lufs": float(report["input_thresh"]),
    }


def normalise(ffmpeg, input_path, output_path, sample_rate=48000, codec="pcm_s24le"):
    """Two-pass loudnorm of `input_path` into `output_path` (WAV by default)."""
    stderr = _run([
        ffmpeg, "-hide_banner", "-nostats", "-i", input_path,
        "-af", f"loudnorm=I={TARGET_I}:TP={TARGET_TP}:LRA={TARGET_LRA}:print_format=json",
        "-f", "null", "-",
    ])
    first = _last_json_block(stderr)

    filter_pass2 = (
        f"loudnorm=I={TARGET_I}:TP={TARGET_TP}:LRA={TARGET_LRA}"
        f":measured_I={first['input_i']}:measured_TP={first['input_tp']}"
        f":measured_LRA={first['input_lra']}:measured_thresh={first['input_thresh']}"
        f":offset={first['target_offset']}:linear=true:print_format=json"
    )
    stderr = _run([
        ffmpeg, "-hide_banner", "-nostats", "-i", input_path,
        "-af", filter_pass2,
        # loudnorm works at 192 kHz internally; resample back for delivery.
        "-ar", str(sample_rate), "-c:a", codec,
        "-y", output_path,
    ])
    second = _last_json_block(stderr)

    output = measure(ffmpeg, output_path)
    return {
        "standard": "EBU R128",
        "target_integrated_lufs": TARGET_I,
        "target_true_peak_dbtp": TARGET_TP,
        "input": {
            "integrated_lufs": float(first["input_i"]),
            "true_peak_dbtp": float(first["input_tp"]),
            "loudness_range_lu": float(first["input_lra"]),
        },
        "normalization_type": second.get("normalization_type", ""),
        "output": output,
        "within_tolerance": abs(output["integrated_lufs"] - TARGET_I) <= 0.5
        and output["true_peak_dbtp"] <= TARGET_TP,
    }
