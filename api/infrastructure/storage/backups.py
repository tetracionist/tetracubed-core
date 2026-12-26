import pulumi
import pulumi_aws as aws
from pulumi import ResourceOptions


def backups_program():
    """A bucket kept apart from the live worlds. Protected: Pulumi refuses to delete it."""
    bucket = aws.s3.Bucket("tetracubed-backups", opts=ResourceOptions(protect=True))
    aws.s3.BucketPublicAccessBlock(
        "tetracubed-backups-private",
        bucket=bucket.id,
        block_public_acls=True,
        block_public_policy=True,
        ignore_public_acls=True,
        restrict_public_buckets=True,
    )
    pulumi.export("bucket", bucket.id)
