"""List processed videos in the final/ prefix of the S3 bucket.

Each entry also lists the delivery files written for the same run under
deliverables/<video_id>-<timestamp>/ (AD script, AD stem, R128 mix). Runs from
before the delivery formats were added have an empty list.
"""
import json
import os
import re

import boto3

BUCKET = os.environ.get("BUCKET_NAME", "")
KEY_PATTERN = re.compile(r"^final/(.+)-(\d{8}-\d{6})\.mp4$")
DELIVERABLE_PATTERN = re.compile(r"^deliverables/([^/]+)/([^/]+)$")

s3 = boto3.client("s3")

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
}


def parse_video_key(obj):
    """Parse an S3 object into a VideoEntry dict, or None if key doesn't match."""
    key = obj["Key"]
    match = KEY_PATTERN.match(key)
    if not match:
        return None

    video_id, timestamp = match.groups()
    filename = key.split("/", 1)[1]

    return {
        "key": key,
        "filename": filename,
        "video_id": video_id,
        "timestamp": timestamp,
        "last_modified": obj["LastModified"].isoformat().replace("+00:00", "Z"),
        "size_bytes": obj["Size"],
    }


def list_objects(prefix):
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        yield from page.get("Contents", [])


def deliverables_by_run():
    """Map run name (<video_id>-<timestamp>) to its delivery files."""
    runs = {}
    for obj in list_objects("deliverables/"):
        match = DELIVERABLE_PATTERN.match(obj["Key"])
        if not match:
            continue
        run, filename = match.groups()
        runs.setdefault(run, []).append({
            "key": obj["Key"],
            "filename": filename,
            "size_bytes": obj["Size"],
        })
    for files in runs.values():
        files.sort(key=lambda f: f["filename"])
    return runs


def lambda_handler(event, context):
    try:
        deliverables = deliverables_by_run()

        videos = []
        for obj in list_objects("final/"):
            entry = parse_video_key(obj)
            if entry:
                run = entry["filename"][: -len(".mp4")]
                entry["deliverables"] = deliverables.get(run, [])
                videos.append(entry)

        videos.sort(key=lambda v: v["last_modified"], reverse=True)

        return {
            "statusCode": 200,
            "headers": CORS_HEADERS,
            "body": json.dumps({"videos": videos}),
        }
    except Exception as e:
        print(f"Failed to list videos: {e}")
        return {
            "statusCode": 500,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "Failed to list videos"}),
        }
