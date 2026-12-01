"""Analyze silence segment clips using the Twelve Labs Pegasus video model.

Each clip includes context padding around the silence gap to provide
narrative context for more accurate visual descriptions.

Model: TwelveLabs Pegasus 1.5 (``twelvelabs.pegasus-1-5-v1:0``). Pegasus 1.5 is
served through cross-Region inference only, so ``PEGASUS_MODEL_ID`` must be a
geo or global inference profile ID (``us.`` / ``global.`` prefix), never the
bare foundation-model ID. Request/response schema per
https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-pegasus-1-5.html
"""
import json
import os

import boto3
from botocore.client import Config

s3 = boto3.client("s3")

MODEL_ID = os.environ.get("PEGASUS_MODEL_ID", "us.twelvelabs.pegasus-1-5-v1:0")
# Optional. Pegasus 1.5 resolves the inference profile from the model ID alone,
# so this header is no longer required. It is still honoured when set so that
# deployments that pin an application inference profile keep working.
INFERENCE_PROFILE_ARN = os.environ.get("PEGASUS_INFERENCE_PROFILE_ARN", "")

# Minimum segment duration (seconds) for Pegasus to accept
MIN_SEGMENT_DURATION = 1.0

# Pegasus 1.5 limits: maxOutputTokens min 512, max 98304 (see docs link above).
PEGASUS_MIN_OUTPUT_TOKENS = 512
PEGASUS_MAX_OUTPUT_TOKENS = 98304
MAX_OUTPUT_TOKENS = min(
    PEGASUS_MAX_OUTPUT_TOKENS,
    max(PEGASUS_MIN_OUTPUT_TOKENS, int(os.environ.get("PEGASUS_MAX_OUTPUT_TOKENS", "2048"))),
)
TEMPERATURE = float(os.environ.get("PEGASUS_TEMPERATURE", "0.2"))


def create_bedrock_client():
    """Create a Bedrock Runtime client (optionally pinning an inference profile)."""
    client = boto3.client(
        "bedrock-runtime",
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        config=Config(signature_version="v4"),
    )
    if INFERENCE_PROFILE_ARN:
        client.meta.events.register(
            "before-call.bedrock-runtime.InvokeModel",
            lambda params, **kwargs: params["headers"].update(
                {"X-Amzn-Bedrock-Inference-Profile-Arn": INFERENCE_PROFILE_ARN}
            ),
        )
    return client


def _extract_message(result):
    """Return the analysis text from a Pegasus response body.

    Pegasus 1.5 (and 1.2) return the text in ``message``. The remaining keys are
    kept as a defensive fallback so a schema tweak degrades to raw JSON instead
    of a crash.
    """
    return (
        result.get("message")
        or result.get("output", {}).get("message")
        or (result.get("content") or [{}])[0].get("text")
        or result.get("completion")
        or json.dumps(result)
    )


def lambda_handler(event, context):
    video_id = event["video_id"]
    bucket = event["bucket"]
    bucket_owner = context.invoked_function_arn.split(":")[4]

    bedrock = create_bedrock_client()

    # Load silence segment metadata
    metadata_key = f"silence-segments/{video_id}/segments-metadata.json"
    metadata_obj = s3.get_object(Bucket=bucket, Key=metadata_key)
    segments = json.loads(metadata_obj["Body"].read())["segments"]

    segment_analyses = []

    # Accumulate Bedrock token usage across all segment invocations.
    # Skipped/too-short/errored segments contribute 0.
    total_input_tokens = 0
    total_output_tokens = 0
    # Accumulate video-seconds submitted to Pegasus. Pegasus INPUT is billed
    # per second of VIDEO (not per input token), so this is the billable input
    # quantity. Count every segment whose clip is actually submitted to Pegasus
    # (duration >= MIN_SEGMENT_DURATION); too-short/skipped segments contribute
    # 0. Errored segments still count their video-seconds since the clip was
    # submitted before the error.
    total_video_seconds = 0.0
    truncated_segments = 0

    for segment in segments:
        if segment["duration"] < MIN_SEGMENT_DURATION:
            segment_analyses.append({
                "segment_index": segment["segment_index"],
                "start_time": segment["start_time"],
                "end_time": segment["end_time"],
                "duration": segment["duration"],
                "analysis": f"Segment too short ({segment['duration']:.1f}s) for video analysis.",
            })
            continue

        # Clip is submitted to Pegasus below: count its video-seconds as billable
        # input regardless of whether the invocation later errors.
        total_video_seconds += segment["duration"]

        s3_uri = f"s3://{bucket}/{segment['s3_key']}"

        prompt = (
            "You are analyzing a video segment to support audio description (described video) "
            "for viewers who are blind or have low vision. "
            "Describe the main visual elements that a viewer needs to know to understand "
            "what is happening on screen. Focus on:\n"
            "- Actions being performed and by whom\n"
            "- Settings and scene changes\n"
            "- Costumes, body language, and facial expressions that convey meaning\n"
            "- On-screen text, graphics, or titles\n"
            "- Only describe what is visually observable — do not infer motivations, "
            "mental states, or interpret meaning beyond what is shown.\n\n"
            "This description will be used to generate a spoken narration inserted "
            "during a pause in dialogue."
        )

        # Pegasus 1.5 request schema. "analysis_mode": "general" is the default
        # free-form mode (the alternative, time_based_metadata, returns
        # timestamped segments and forbids inputPrompt). The S3 bucket must be
        # in the same Region as the request, even with a geo/global profile.
        request_body = {
            "analysis_mode": "general",
            "inputPrompt": prompt,
            "mediaSource": {
                "s3Location": {"uri": s3_uri, "bucketOwner": bucket_owner}
            },
            "temperature": TEMPERATURE,
            "maxOutputTokens": MAX_OUTPUT_TOKENS,
        }

        try:
            response = bedrock.invoke_model(
                modelId=MODEL_ID,
                contentType="application/json",
                accept="application/json",
                body=json.dumps(request_body),
            )
            result = json.loads(response["body"].read().decode())
            analysis = _extract_message(result)

            # Pegasus 1.5 reports "stopReason" ("stop" | "length"); 1.2 used
            # "finishReason". A "length" stop means the description was cut at
            # maxOutputTokens; record it so the run can be inspected.
            stop_reason = result.get("stopReason") or result.get("finishReason")
            if stop_reason == "length":
                truncated_segments += 1
                print(
                    f"Pegasus output truncated at {MAX_OUTPUT_TOKENS} tokens for "
                    f"segment {segment['segment_index']}"
                )

            # Accumulate token usage. Pegasus 1.5 returns snake_case
            # input_tokens/output_tokens in the body; 1.2 used
            # InputTokenCount/OutputTokenCount. Fall back to the Bedrock
            # response headers when the body omits the counts.
            headers = response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
            input_tokens = (
                result.get("input_tokens")
                or result.get("InputTokenCount")
                or result.get("usage", {}).get("input_tokens")
                or headers.get("x-amzn-bedrock-input-token-count")
                or 0
            )
            output_tokens = (
                result.get("output_tokens")
                or result.get("OutputTokenCount")
                or result.get("usage", {}).get("output_tokens")
                or headers.get("x-amzn-bedrock-output-token-count")
                or 0
            )
            total_input_tokens += int(input_tokens)
            total_output_tokens += int(output_tokens)
        except Exception as e:
            print(f"Pegasus error for segment {segment['segment_index']}: {e}")
            analysis = f"Error analyzing segment: {e}"

        segment_analyses.append({
            "segment_index": segment["segment_index"],
            "start_time": segment["start_time"],
            "end_time": segment["end_time"],
            "duration": segment["duration"],
            "analysis": analysis,
        })

    output_key = f"analyses/{video_id}/segment-analyses.json"
    s3.put_object(
        Bucket=bucket,
        Key=output_key,
        Body=json.dumps(
            {"model_id": MODEL_ID, "segment_analyses": segment_analyses}, indent=2
        ),
    )

    return {
        "statusCode": 200,
        "video_id": video_id,
        "bucket": bucket,
        "segments_analyzed": len(segment_analyses),
        "cost_metadata": {
            "model_id": MODEL_ID,
            "pegasus_video_seconds": total_video_seconds,
            "bedrock_input_tokens": total_input_tokens,
            "bedrock_output_tokens": total_output_tokens,
            "truncated_segments": truncated_segments,
        },
    }
