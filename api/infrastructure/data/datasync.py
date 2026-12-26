import pulumi
import pulumi_aws as aws
from pulumi import ComponentResource, ResourceOptions

# ops.json is left out on purpose: it is rebuilt from OPS on every start.
SAVED_PATHS = "|".join([
    "/world",
    "/config",
    "/server.properties",
    "/whitelist.json",
    "/banned-players.json",
    "/banned-ips.json",
])

TASK_OPTIONS = {
    "atime": "BEST_EFFORT",
    "gid": "INT_VALUE",
    "log_level": "BASIC",
    "mtime": "PRESERVE",
    "object_tags": "PRESERVE",
    "overwrite_mode": "ALWAYS",
    "posix_permissions": "PRESERVE",
    "preserve_deleted_files": "PRESERVE",
    "preserve_devices": "NONE",
    "security_descriptor_copy_flags": "NONE",
    "task_queueing": "ENABLED",
    "transfer_mode": "CHANGED",
    "uid": "INT_VALUE",
    "verify_mode": "ONLY_FILES_TRANSFERRED",
}


class DataSyncComponent(ComponentResource):
    """Copies one world between its S3 folder and its EFS file system."""

    def __init__(self, name: str, config, base: dict, efs, s3_prefix: str,
                 opts: ResourceOptions = None):
        super().__init__("custom:data:DataSync", name, None, opts)
        child = ResourceOptions(parent=self)

        account = aws.get_caller_identity().account_id
        region = aws.get_region().region

        s3 = aws.datasync.S3Location(
            f"{name}-s3-location",
            s3_bucket_arn=config.s3_bucket_name.apply(lambda bucket: f"arn:aws:s3:::{bucket}"),
            s3_config={
                "bucket_access_role_arn": pulumi.Output.all(
                    config.datasync_s3_bucket_access_role, config.s3_bucket_name
                ).apply(
                    lambda args: args[0]
                    .replace("{account_id}", account)
                    .replace("{bucket_name}", args[1])
                ),
            },
            s3_storage_class="STANDARD",
            subdirectory=s3_prefix,
            opts=child,
        )
        efs_location = aws.datasync.EfsLocation(
            f"{name}-efs-location",
            ec2_config={
                "security_group_arns": [base["efs_sg_arn"]],
                "subnet_arn": base["subnet_arn"],
            },
            efs_file_system_arn=efs.efs.arn,
            in_transit_encryption="NONE",
            opts=ResourceOptions(parent=self, depends_on=[efs.efs_mount_target]),
        )

        def task(label, source, destination):
            return aws.datasync.Task(
                f"{name}-{label}",
                name=f"{name} {label}",
                source_location_arn=source.arn,
                destination_location_arn=destination.arn,
                cloudwatch_log_group_arn=f"arn:aws:logs:{region}:{account}:log-group:/aws/datasync",
                includes={"filter_type": "SIMPLE_PATTERN", "value": SAVED_PATHS},
                options=TASK_OPTIONS,
                opts=child,
            )

        self.efs_to_s3_task = task("efs-to-s3", efs_location, s3)
        self.s3_to_efs_task = task("s3-to-efs", s3, efs_location)
