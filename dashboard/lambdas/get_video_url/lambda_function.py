"""Presigned GET URL for a processed video, an input video or a delivery file.

Pass ?download=1 to get a URL that makes the browser save the file
(Content-Disposition: attachment) instead of opening it.
"""
import json
import os
import re
from urllib.parse import unquote

import boto3

BUCKET = os.environ.get("BUCKET_NAME", "")

s3 = boto3.client("s3")

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
}

# Allowed S3 key prefixes for presigned URL generation
ALLOWED_PREFIXES = ("final/", "input/", "deliverables/")
SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,200}$")


def lambda_handler(event, context):
    try:
        raw_key = event.get("pathParameters", {}).get("id", "")
        key = unquote(raw_key)

        # Validate key prefix to prevent unauthorized access to other objects
        if not key.startswith(ALLOWED_PREFIXES):
            return {
                "statusCode": 403,
                "headers": CORS_HEADERS,
                "body": json.dumps({"error": "Access denied: invalid key prefix"}),
            }

        # Validate key doesn't contain path traversal
        if ".." in key:
            return {
                "statusCode": 400,
                "headers": CORS_HEADERS,
                "body": json.dumps({"error": "Invalid key"}),
            }

        params = {"Bucket": BUCKET, "Key": key}
        query = event.get("queryStringParameters") or {}
        if query.get("download") in ("1", "true"):
            filename = key.rsplit("/", 1)[-1]
            if key.startswith("deliverables/"):
                # deliverables/<run>/<file> -> <run>_<file>, so downloads
                # from different runs do not overwrite each other.
                filename = "_".join(key.split("/")[1:3])
            if SAFE_FILENAME.match(filename):
                params["ResponseContentDisposition"] = f'attachment; filename="{filename}"'
            else:
                params["ResponseContentDisposition"] = "attachment"

        url = s3.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=3600,
        )

        return {
            "statusCode": 200,
            "headers": CORS_HEADERS,
            "body": json.dumps({"url": url}),
        }
    except Exception as e:
        return {
            "statusCode": 500,
            "headers": CORS_HEADERS,
            "body": json.dumps({"error": "Failed to generate URL"}),
        }
