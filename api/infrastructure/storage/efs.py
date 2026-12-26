import pulumi
import pulumi_aws as aws
from pulumi import ComponentResource, ResourceOptions


class EfsComponent(ComponentResource):
    def __init__(self, name: str, base: dict, opts: ResourceOptions = None):
        super().__init__("custom:storage:EFS", name, None, opts)

        self.efs = aws.efs.FileSystem(
            "minecraftEFS",
            lifecycle_policies=[
                {
                    "transitionToIa": "AFTER_30_DAYS",
                }
            ],
            # No creation_token - AWS auto-generates a stable one (prevents rotation on updates)
            tags={"Name": f"minecraft-{name}"},
            opts=ResourceOptions(parent=self)  # No protection - EFS is ephemeral storage
        )

        self.efs_mount_target = aws.efs.MountTarget(
            "efsMountTarget",
            file_system_id=self.efs.id,
            subnet_id=base["subnet_id"],
            security_groups=[base["efs_sg_id"]],
            opts=ResourceOptions(parent=self)
        )

        self.register_outputs({
            "efs_id": self.efs.id,
            "efs_arn": self.efs.arn,
            "efs_mount_target_id": self.efs_mount_target.id,
        })
