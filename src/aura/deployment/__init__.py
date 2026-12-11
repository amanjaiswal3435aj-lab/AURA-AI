"""Phase 19 Windows deployment, backup/restore, and operational helpers."""

from aura.deployment.deployment import (
    DeploymentBundleSpec,
    create_config_and_data_backup,
    restore_from_backup,
)
from aura.deployment.windows_ops import (
    WINDOWS_RUN_KEY_PATH,
    WindowsStartupSpec,
    build_startup_reg_script,
    create_diagnostics_archive,
    remove_paths_safely,
)

__all__ = [
    "WINDOWS_RUN_KEY_PATH",
    "DeploymentBundleSpec",
    "WindowsStartupSpec",
    "build_startup_reg_script",
    "create_config_and_data_backup",
    "create_diagnostics_archive",
    "remove_paths_safely",
    "restore_from_backup",
]
