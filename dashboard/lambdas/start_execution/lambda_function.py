"""Start a DVI pipeline execution."""
import json
import os
import re
import time

import boto3

BUCKET = os.environ.get("BUCKET_NAME", "")
STATE_MACHINE_ARN = os.environ.get("STATE_MACHINE_ARN", "")

sfn = boto3.client("stepfunctions")

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
}

# Allow alphanumeric, hyphens, and underscores only
VIDEO_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,127}$")

# Optional language inputs. Only the format is checked here; ValidateInput (the
# first pipeline step) checks the value against the supported language list and
# fails the execution with a clear message before any paid step runs.
LANGUAGE_CODE_PATTERN = re.compile(r"^[a-z]{2}-[A-Z]{2}$")
VOICE_ID_PATTERN = re.compile(r"^[A-Za-z]{2,20}$")

# Default minimum silence gap (seconds)
DEFAULT_MIN_SILENCE = 4.0


def lambda_handler(event, context):
    try:
        body = json.loads(event.get("body", "{}"))
    except (json.JSONDecodeError, TypeError):
        return {
            "statusCode": 400,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "Invalid JSON body"}),
        }

    video_id = body.get("video_id")
    if not video_id:
        return {
            "statusCode": 400,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "Missing required field: video_id"}),
        }

    if not VIDEO_ID_PATTERN.match(video_id):
        return {
            "statusCode": 400,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "Invalid video_id. Must be alphanumeric with hyphens/underscores, max 128 chars."}),
        }

    # Optional pipeline parameters
    min_silence_duration = body.get("min_silence_duration", DEFAULT_MIN_SILENCE)
    try:
        min_silence_duration = float(min_silence_duration)
        if min_silence_duration < 2.0 or min_silence_duration > 30.0:
            raise ValueError()
    except (ValueError, TypeError):
        return {
            "statusCode": 400,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "min_silence_duration must be between 2 and 30 seconds."}),
        }

    language_code = body.get("language_code")
    voice_id = body.get("voice_id")
    if language_code is not None and (
        not isinstance(language_code, str) or not LANGUAGE_CODE_PATTERN.match(language_code)
    ):
        return {
            "statusCode": 400,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "language_code must look like en-US or es-ES."}),
        }
    if voice_id is not None and (
        not isinstance(voice_id, str) or not VOICE_ID_PATTERN.match(voice_id)
    ):
        return {
            "statusCode": 400,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "voice_id must be a Polly voice name such as Matthew or Lucia."}),
        }

    execution_input = {
        "video_id": video_id,
        "bucket": BUCKET,
        "min_silence_duration": min_silence_duration,
    }
    if language_code:
        execution_input["language_code"] = language_code
    if voice_id:
        execution_input["voice_id"] = voice_id

    timestamp = int(time.time())

    try:
        response = sfn.start_execution(
            stateMachineArn=STATE_MACHINE_ARN,
            name=f"{video_id}-{timestamp}",
            input=json.dumps(execution_input),
        )

        return {
            "statusCode": 200,
            "headers": CORS_HEADERS,
            "body": json.dumps({
                "execution_arn": response["executionArn"],
                "start_date": response["startDate"].isoformat().replace("+00:00", "Z"),
            }),
        }
    except Exception as e:
        print(f"Failed to start execution: {e}")
        return {
            "statusCode": 500,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "Failed to start execution"}),
        }
