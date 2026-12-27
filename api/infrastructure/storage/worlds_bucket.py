import pulumi_aws as aws
from pulumi import ResourceOptions


def worlds_bucket(name: str, opts: ResourceOptions | None = None) -> aws.s3.Bucket:
    """The bucket our worlds are saved to. It was made by hand and holds the only
    saved copy of each world, so it's adopted, never created:

    - `import_` takes over the existing bucket. Pulumi never makes a new one.
    - `protect` makes Pulumi refuse to delete it.
    - `retain_on_delete` means that even if it's taken out of this code, or the
      stack is removed, the bucket itself is left alone.
    - `ignore_changes` leaves every setting made by hand as it is.

    On top of that: versions are kept, so a save that overwrites a good world can
    be undone, and old versions are cleared after 30 days so they don't pile up."""
    opts = ResourceOptions.merge(opts, ResourceOptions(
        import_=name, protect=True, retain_on_delete=True, ignore_changes=["*"],
    ))
    bucket = aws.s3.Bucket("worlds-bucket", bucket=name, opts=opts)
    child = ResourceOptions.merge(
        ResourceOptions(provider=opts.provider) if opts.provider else None,
        ResourceOptions(retain_on_delete=True, depends_on=[bucket]),
    )
    aws.s3.BucketVersioning(
        "worlds-bucket-versions", bucket=bucket.id,
        versioning_configuration={"status": "Enabled"}, opts=child,
    )
    aws.s3.BucketLifecycleConfiguration(
        "worlds-bucket-tidy", bucket=bucket.id,
        rules=[{
            "id": "clear-old-versions", "status": "Enabled", "filter": {},
            "noncurrent_version_expiration": {"noncurrent_days": 30},
            "abort_incomplete_multipart_upload": {"days_after_initiation": 7},
        }],
        opts=child,
    )
    return bucket
