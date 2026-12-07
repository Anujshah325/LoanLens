from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError

from app.core.config import settings
from app.core.storage import download_file, ensure_bucket_exists, generate_presigned_post


@patch("app.core.storage.s3_client")
def test_ensure_bucket_exists_success(mock_s3):
    mock_s3.head_bucket.return_value = {}
    ensure_bucket_exists()
    mock_s3.head_bucket.assert_called_once_with(Bucket=settings.S3_BUCKET_NAME)

@patch("app.core.storage.s3_client")
def test_ensure_bucket_exists_access_denied(mock_s3):
    # Should not crash, just logs a warning
    error_response = {'Error': {'Code': '403'}}
    mock_s3.head_bucket.side_effect = ClientError(error_response, 'HeadBucket')
    ensure_bucket_exists()
    mock_s3.head_bucket.assert_called_once()
    mock_s3.create_bucket.assert_not_called()

@patch("app.core.storage.s3_client")
def test_ensure_bucket_exists_not_found_creates_bucket(mock_s3):
    error_response = {'Error': {'Code': '404'}}
    mock_s3.head_bucket.side_effect = ClientError(error_response, 'HeadBucket')
    ensure_bucket_exists()
    mock_s3.head_bucket.assert_called_once()
    mock_s3.create_bucket.assert_called_once()

@patch("app.core.storage.s3_client")
def test_generate_presigned_post_success(mock_s3):
    mock_s3.generate_presigned_post.return_value = {"url": "http://s3", "fields": {}}
    result = generate_presigned_post("test.pdf")
    assert result["url"] == "http://s3"
    mock_s3.generate_presigned_post.assert_called_once()

@patch("app.core.storage.s3_client")
def test_generate_presigned_post_failure(mock_s3):
    error_response = {'Error': {'Code': '500'}}
    mock_s3.generate_presigned_post.side_effect = ClientError(
        error_response, 'GeneratePresignedPost'
    )
    with pytest.raises(RuntimeError):
        generate_presigned_post("test.pdf")

@patch("app.core.storage.s3_client")
def test_download_file_success(mock_s3):
    download_file("test.pdf", "/tmp/test.pdf")
    mock_s3.download_file.assert_called_once_with(
        settings.S3_BUCKET_NAME, "test.pdf", "/tmp/test.pdf"
    )

@patch("app.core.storage.s3_client")
def test_download_file_failure(mock_s3):
    error_response = {'Error': {'Code': '404'}}
    mock_s3.download_file.side_effect = ClientError(error_response, 'DownloadFile')
    with pytest.raises(RuntimeError):
        download_file("test.pdf", "/tmp/test.pdf")
