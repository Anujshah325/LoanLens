"""
app/core/storage.py
-------------------
S3 Storage utilities for generating presigned URLs and downloading files.
"""
import logging
import boto3
from botocore.client import Config
from botocore.exceptions import ClientError
from app.core.config import settings

logger = logging.getLogger(__name__)

# Initialize the S3 client
def get_s3_client():
    return boto3.client(
        "s3",
        endpoint_url=settings.S3_ENDPOINT_URL,
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        region_name=settings.AWS_REGION,
        config=Config(signature_version="s3v4"),
    )

s3_client = get_s3_client()

def check_storage_ready() -> None:
    """
    Readiness probe for object storage: confirms bucket is reachable via head_bucket.
    A 403/AccessDenied response means the bucket exists (lacks s3:HeadBucket), which
    is treated as reachable (matching ensure_bucket_exists). Raises on failure.
    """
    try:
        s3_client.head_bucket(Bucket=settings.S3_BUCKET_NAME)
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code")
        if error_code in ("403", "AccessDenied"):
            return
        raise


def ensure_bucket_exists():
    """
    Verify the S3 bucket is accessible at startup.
    A 403 Forbidden response means the bucket exists but the IAM user lacks
    s3:HeadBucket — this is acceptable since PutObject & GetObject are what we need.
    A 404 means the bucket genuinely doesn't exist and we attempt to create it.
    """
    try:
        s3_client.head_bucket(Bucket=settings.S3_BUCKET_NAME)
        logger.info("S3 bucket '%s' confirmed accessible.", settings.S3_BUCKET_NAME)
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code")
        if error_code in ("403", "AccessDenied"):
            # Bucket exists; IAM role simply lacks s3:HeadBucket — non-fatal.
            logger.warning(
                "S3 bucket '%s' exists but HeadBucket is not permitted for this IAM user. "
                "Upload/download operations will still work if s3:PutObject/GetObject are allowed.",
                settings.S3_BUCKET_NAME,
            )
        elif error_code == "404":
            logger.info("Bucket '%s' does not exist. Creating it...", settings.S3_BUCKET_NAME)
            try:
                if settings.AWS_REGION == "us-east-1":
                    s3_client.create_bucket(Bucket=settings.S3_BUCKET_NAME)
                else:
                    s3_client.create_bucket(
                        Bucket=settings.S3_BUCKET_NAME,
                        CreateBucketConfiguration={"LocationConstraint": settings.AWS_REGION},
                    )
                logger.info("Bucket '%s' created successfully.", settings.S3_BUCKET_NAME)
            except ClientError as ce:
                logger.error("Failed to create bucket: %s", ce)
        else:
            logger.warning("Unexpected S3 response checking bucket '%s': %s", settings.S3_BUCKET_NAME, e)

def generate_presigned_post(object_name: str, expiration: int = 3600) -> dict:
    """
    Generate a presigned POST URL for direct client-to-S3 upload.
    Note: ACL conditions are omitted because AWS buckets created after April 2023
    have Object Ownership set to 'BucketOwnerEnforced', which disables ACLs.
    """
    try:
        response = s3_client.generate_presigned_post(
            Bucket=settings.S3_BUCKET_NAME,
            Key=object_name,
            Conditions=[
                ["content-length-range", 1, 20 * 1024 * 1024],  # 20 MB limit enforced by S3
            ],
            ExpiresIn=expiration,
        )
        return response
    except ClientError as e:
        logger.error("Failed to generate presigned POST URL: %s", e)
        raise RuntimeError("Failed to generate upload URL") from e

def download_file(object_name: str, file_path: str):
    """
    Download a file from S3 to a local path.
    """
    try:
        s3_client.download_file(settings.S3_BUCKET_NAME, object_name, file_path)
    except ClientError as e:
        logger.error("Failed to download file from S3 (%s): %s", object_name, e)
        raise RuntimeError(f"Failed to download file: {object_name}") from e
