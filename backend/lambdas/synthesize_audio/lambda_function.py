"""Synthesize DVI narration text to speech using Amazon Polly.

Engine and voice are configurable (``POLLY_ENGINE``, ``POLLY_VOICE_ID``,
optional ``POLLY_LANGUAGE_CODE``). The default is the ``generative`` engine with
the ``Matthew`` (en-US) voice. If the chosen voice does not support the
requested engine, Polly raises ``EngineNotSupportedException`` and the function
falls back automatically through ``neural`` and then ``standard``. The engine
actually used is recorded per segment and in ``cost_metadata`` so the cost
report can price each character at the right rate.

The voice and language come from the execution's ``language`` object (set by
ValidateInput from the ``language_code``/``voice_id`` inputs); the environment
values are the defaults for direct invocations without one.
"""
import json
import os
from io import BytesIO

import boto3
from mutagen.mp3 import MP3

s3 = boto3.client("s3")
REGION = os.environ.get("AWS_REGION", "us-east-1")
polly = boto3.client("polly", region_name=REGION)

VOICE_ID = os.environ.get("POLLY_VOICE_ID", "Matthew")
ENGINE = os.environ.get("POLLY_ENGINE", "generative")
# Optional; only needed for bilingual voices. Empty means Polly's default.
LANGUAGE_CODE = os.environ.get("POLLY_LANGUAGE_CODE", "")

# Fallback order when a voice does not support the requested engine.
ENGINE_FALLBACK_ORDER = ["generative", "long-form", "neural", "standard"]


def _fallback_engines(engine):
    """Engines to try after `engine`, in order of decreasing quality."""
    if engine in ENGINE_FALLBACK_ORDER:
        return ENGINE_FALLBACK_ORDER[ENGINE_FALLBACK_ORDER.index(engine) + 1:]
    return ["neural", "standard"]


def synthesize(text, engine, voice_id=VOICE_ID, language_code=LANGUAGE_CODE):
    """Call Polly once with the given voice, language and engine."""
    params = {
        "Text": text,
        "TextType": "text",
        "OutputFormat": "mp3",
        "VoiceId": voice_id,
        "Engine": engine,
    }
    if language_code:
        params["LanguageCode"] = language_code
    return polly.synthesize_speech(**params)


def synthesize_with_fallback(text, preferred_engine, voice_id=VOICE_ID, language_code=LANGUAGE_CODE):
    """Synthesize `text`, falling back to lesser engines the voice supports.

    Returns (response, engine_used).
    """
    engines = [preferred_engine] + _fallback_engines(preferred_engine)
    last_error = None
    for engine in engines:
        try:
            return synthesize(text, engine, voice_id, language_code), engine
        except polly.exceptions.EngineNotSupportedException as e:
            print(f"Voice {voice_id} does not support engine '{engine}': {e}")
            last_error = e
        except polly.exceptions.ValidationException as e:
            # Some voice/engine mismatches surface as a ValidationException.
            if "engine" not in str(e).lower():
                raise
            print(f"Voice {voice_id} rejected engine '{engine}': {e}")
            last_error = e
    raise last_error


def lambda_handler(event, context):
    video_id = event["video_id"]
    bucket = event["bucket"]
    language = event.get("language") or {}
    voice_id = language.get("voice_id") or VOICE_ID
    language_code = language.get("language_code") or LANGUAGE_CODE

    dvi_key = f"dvi/{video_id}/dvi-segments.json"
    dvi_obj = s3.get_object(Bucket=bucket, Key=dvi_key)
    segments = json.loads(dvi_obj["Body"].read())["segments"]

    audio_files = []
    # Accumulate Polly-billed characters for cost reporting. Synthesis uses
    # TextType="text" (no SSML), so billed characters equal len(dvi_text).
    # Characters are also broken down per engine because generative, neural and
    # standard are priced differently.
    polly_characters = 0
    polly_characters_by_engine = {}
    # Once a fallback happens, keep using the engine that worked so every
    # segment is voiced consistently and we do not pay a failed call per clip.
    engine_in_use = ENGINE

    for i, segment in enumerate(segments):
        # Use plain text. The generate_dvi step already constrains text length
        # to fit the gap.
        response, engine_used = synthesize_with_fallback(
            segment["dvi_text"], engine_in_use, voice_id, language_code
        )
        if engine_used != engine_in_use:
            print(f"Falling back from engine '{engine_in_use}' to '{engine_used}' for voice {voice_id}")
            engine_in_use = engine_used

        # Billed characters for this segment. Plain text means this equals the
        # input length; cross-check the x-amzn-RequestCharacters response header
        # when present, falling back to len(dvi_text).
        billed_chars = len(segment["dvi_text"])
        request_chars = (
            response.get("ResponseMetadata", {})
            .get("HTTPHeaders", {})
            .get("x-amzn-requestcharacters")
        )
        if request_chars is not None:
            try:
                billed_chars = int(request_chars)
            except (TypeError, ValueError):
                pass
        polly_characters += billed_chars
        polly_characters_by_engine[engine_used] = (
            polly_characters_by_engine.get(engine_used, 0) + billed_chars
        )

        audio_data = response["AudioStream"].read()

        audio_key = f"audio/{video_id}/dvi_{i:03d}.mp3"
        s3.put_object(
            Bucket=bucket, Key=audio_key, Body=audio_data, ContentType="audio/mpeg"
        )

        # Get actual audio duration using mutagen
        try:
            audio_file = MP3(BytesIO(audio_data))
            actual_audio_duration = audio_file.info.length
        except Exception as e:
            print(f"Warning: Could not determine audio duration for segment {i}: {e}")
            actual_audio_duration = None

        audio_files.append({
            "index": i,
            "audio_key": audio_key,
            "start": segment["start"],
            "silence_duration": segment["duration"],
            "actual_audio_duration": actual_audio_duration,
            "text": segment["dvi_text"],
            "voice_id": voice_id,
            "engine": engine_used,
        })

    metadata_key = f"audio/{video_id}/audio-metadata.json"
    s3.put_object(
        Bucket=bucket,
        Key=metadata_key,
        Body=json.dumps(
            {
                "voice_id": voice_id,
                "language_code": language_code,
                "engine_requested": ENGINE,
                "engine_used": engine_in_use,
                "audio_files": audio_files,
            },
            indent=2,
        ),
    )

    return {
        "statusCode": 200,
        "video_id": video_id,
        "bucket": bucket,
        "audio_files_generated": len(audio_files),
        "cost_metadata": {
            "polly_voice_id": voice_id,
            "polly_language_code": language_code,
            "polly_engine": engine_in_use,
            "polly_characters": polly_characters,
            "polly_characters_by_engine": polly_characters_by_engine,
        },
    }
