#
# Copyright 2021-2023 Canonical Ltd.
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License version 3 as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program; if not, write to the Free Software Foundation,
# Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301, USA.
#

"""LXC wrapper."""

from __future__ import annotations

import contextlib
import enum
import json
import logging
import os
import pathlib
import shlex
import subprocess
import threading
import time
import warnings
from collections import deque
from datetime import datetime, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    cast,
    overload,
)

import yaml

from craft_providers import errors
from craft_providers.lxd.lxd_instance_status import (
    LXDInstanceState,
    ProviderInstanceStatus,
)
from craft_providers.util import retry

from .errors import LXDError

if TYPE_CHECKING:
    import builtins
    from collections.abc import Callable, Sequence

logger = logging.getLogger(__name__)

# Times to attempt launching an instance before failing.
MAX_RETRIES = 3

# Seconds between polls of the instance status after a failed start, and the
# maximum seconds to wait for it to stop before retrying anyway.
START_RETRY_POLL_INTERVAL = 0.5
START_RETRY_POLL_TIMEOUT = 10.0

# Seconds to wait before retrying a failed start, multiplied by the attempt number.
START_RETRY_BACKOFF = 1.0

# Error substrings from `lxc launch` that indicate a transient remote image fetch failure.
_TRANSIENT_LAUNCH_IMAGE_ERRORS = (
    "Failed getting remote image info",
    "Failed transferring image",
    "Error transferring image",
)


class StdinType(enum.Enum):
    """Mappings for input stream to pass to stdin for lxc commands."""

    INTERACTIVE = subprocess.DEVNULL
    NULL = None


def load_yaml_flat(data: str) -> dict[str, Any]:
    """Load yaml without additional resolvers.

    LXD may return YAML that has datetimes that are not valid when parsed to
    datetime.datetime().  Instead just use the base loader and avoid resolving
    this type (and others).
    """
    result = yaml.load(data, Loader=yaml.BaseLoader)  # noqa: S506, does not do any type coercion and thus is safe
    if isinstance(result, dict):
        return cast(dict[str, Any], result)

    logger.debug(
        "Expected to receive a flat mapping of values from YAML deserialization, instead received:"
    )
    logger.debug(f"{result}")
    raise ValueError("Internal error: Malformed YAML input")


def load_yaml_list(data: str) -> list[dict[str, Any]]:
    """Load yaml without additional resolvers.

    LXD may return YAML that has datetimes that are not valid when parsed to
    datetime.datetime().  Instead just use the base loader and avoid resolving
    this type (and others).
    """
    result = yaml.load(data, Loader=yaml.BaseLoader)  # noqa: S506
    if isinstance(result, list):
        return cast(list[dict[str, Any]], result)
    logger.debug(
        "Expected to receive a list of values from YAML deserialization, instead received:"
    )
    logger.debug(f"{result}")
    raise ValueError("Internal error: Malformed YAML input")


class LXC:
    """Wrapper for lxc command-line interface."""

    def __init__(
        self,
        *,
        lxc_path: pathlib.Path = pathlib.Path("lxc"),
    ) -> None:
        self.lxc_path = lxc_path
        self.lxc_lock = threading.Lock()

    # Overloads are based on overloads on typeshed
    # https://github.com/python/typeshed/blob/main/stdlib/subprocess.pyi#L89
    @overload
    def _run_lxc(
        self,
        command: Sequence[str],
        *,
        check: bool = True,
        project: str | None = None,
        stdin: StdinType = StdinType.INTERACTIVE,
        text: Literal[False] | None = None,
        encoding: None = None,
        errors: None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[bytes]: ...
    @overload
    def _run_lxc(
        self,
        command: Sequence[str],
        *,
        check: bool = True,
        project: str | None = None,
        stdin: StdinType = StdinType.INTERACTIVE,
        text: Literal[True],
        encoding: str | None = None,
        errors: str | None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]: ...
    @overload
    def _run_lxc(
        self,
        command: Sequence[str],
        *,
        check: bool = True,
        project: str | None = None,
        stdin: StdinType = StdinType.INTERACTIVE,
        text: bool | None = None,
        encoding: str,
        errors: str | None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]: ...
    @overload
    def _run_lxc(
        self,
        command: Sequence[str],
        *,
        check: bool = True,
        project: str | None = None,
        stdin: StdinType = StdinType.INTERACTIVE,
        text: bool | None = None,
        encoding: str | None = None,
        errors: str,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]: ...
    def _run_lxc(
        self,
        command: Sequence[str],
        *,
        check: bool = True,
        project: str | None = None,
        stdin: StdinType = StdinType.INTERACTIVE,
        text: bool | None = None,
        encoding: str | None = None,
        errors: str | None = None,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[Any]:
        """Execute lxc command on host, allowing output to console.

        Handles the --project=project options if project is specified.
        :param command: lxc command to execute.
        :param check: Check if the lxc command exits with a non-zero exit code.
        :param project: Name of LXD project.
        :param stdin: What input stream to pass to lxc.
        :param kwargs: Additional parameters to pass to the lxc command.

        :returns: Completed process.
        """
        lxc_cmd = [str(self.lxc_path)]

        if project is not None:
            lxc_cmd += ["--project", project]

        lxc_cmd += command

        logger.debug("Executing on host: %s", shlex.join(lxc_cmd))

        with self.lxc_lock:
            # for subprocess, input takes priority over stdin
            if "input" in kwargs:
                return subprocess.run(
                    lxc_cmd,
                    check=check,
                    text=text,
                    encoding=encoding,
                    errors=errors,
                    **kwargs,
                )

            return subprocess.run(
                lxc_cmd,
                check=check,
                text=text,
                encoding=encoding,
                errors=errors,
                stdin=stdin.value,
                **kwargs,
            )

    def config_device_add_disk(
        self,
        *,
        instance_name: str,
        source: pathlib.Path,
        path: pathlib.PurePath,
        device: str,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Mount host source directory to target mount point.

        :param instance_name: Name of instance.
        :param source: Host path.
        :param path: Mount target in instance.
        :param device: Name of device.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = [
            "config",
            "device",
            "add",
            f"{remote}:{instance_name}",
            device,
            "disk",
            f"source={source.as_posix()}",
            f"path={path.as_posix()}",
        ]

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to add disk to instance {instance_name!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def config_device_remove(
        self,
        *,
        instance_name: str,
        device: str,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Mount host source directory to target mount point.

        :param instance_name: Name of instance.
        :param device: Name of device.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["config", "device", "remove", f"{remote}:{instance_name}", device]

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to remove device from instance {instance_name!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def config_device_show(
        self, *, instance_name: str, project: str = "default", remote: str = "local"
    ) -> dict[str, Any]:
        """Show full device configuration.

        :param instance_name: Name of instance.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["config", "device", "show", f"{remote}:{instance_name}"]

        try:
            proc = self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to show devices for instance {instance_name!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

        return load_yaml_flat(proc.stdout.decode())

    def config_get(
        self,
        *,
        instance_name: str,
        key: str,
        project: str = "default",
        remote: str = "local",
    ) -> str:
        """Get the value of an instance's config key.

        This command only returns a single string value. It is different in behavior
        than most other lxc commands, which can return multiple lines of yaml (like
        `lxc config show`).

        :param instance_name: Name of instance.
        :param key: Config key name.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :returns: String containing the key's value. If the key does not exist, then
        an empty string is returned.

        :raises LXDError: on unexpected error.
        """
        command = ["config", "get", f"{remote}:{instance_name}", key]

        try:
            return self._run_lxc(
                command, project=project, check=True, text=True, capture_output=True
            ).stdout.rstrip()
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=(
                    f"Failed to get value for config key {key!r} "
                    f"for instance {instance_name!r}."
                ),
                details=errors.details_from_called_process_error(error),
            ) from error

    def config_set(
        self,
        *,
        instance_name: str,
        key: str,
        value: str,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Set instance_name configuration key.

        :param instance_name: Name of instance.
        :param key: Config key name.
        :param value: Config key value.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["config", "set", f"{remote}:{instance_name}", key, value]

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=(
                    f"Failed to set config key {key!r} to {value!r}"
                    f" for instance {instance_name!r}."
                ),
                details=errors.details_from_called_process_error(error),
            ) from error

    def copy(
        self,
        *,
        source_remote: str = "local",
        source_instance_name: str,
        destination_remote: str = "local",
        destination_instance_name: str,
        project: str = "default",
    ) -> None:
        """Copy instances within or in between LXD servers.

        Calls `lxc copy <source_remote>:<source_instance_name> <destination_remote>:
        destination_instance_name>`. A running instance can be copied but the manpages
        state "This may cause data corruption or data loss depending on the used
        filesystem and applications. Use with care."

        :param source_remote: Name of source LXD remote.
        :param source_instance_name: Name of instance to copy from.
        :param destination_remote: Name of remote LXD destination.
        :param destination_instance_name: Name of instance to copy to.
        :param project: Name of LXD project.

        :raises LXDError: on unexpected error.
        """
        source = f"{source_remote}:{source_instance_name}"
        destination = f"{destination_remote}:{destination_instance_name}"

        command = ["copy", source, destination]

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=(f"Failed to copy instance {source!r} to {destination!r}."),
                details=errors.details_from_called_process_error(error),
            ) from error

    def delete(
        self,
        *,
        instance_name: str,
        force: bool = False,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Delete instance.

        :param instance_name: Name of instance.
        :param force: Force deletion if running.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["delete", f"{remote}:{instance_name}"]

        if force:
            command.append("--force")

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to delete instance {instance_name!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    @overload
    def exec(
        self,
        *,
        command: Sequence[str],
        instance_name: str,
        runner: Callable[..., subprocess.Popen[str]],
        cwd: str | None = None,
        mode: str | None = None,
        project: str = "default",
        remote: str = "local",
        timeout: float | None = None,
        check: bool = False,
        **kwargs: Any,
    ) -> subprocess.Popen[str]: ...
    @overload
    def exec(
        self,
        *,
        command: Sequence[str],
        instance_name: str,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        cwd: str | None = None,
        mode: str | None = None,
        project: str = "default",
        remote: str = "local",
        timeout: float | None = None,
        check: bool = False,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]: ...
    def exec(  # noqa: PLR0913
        self,
        *,
        command: Sequence[str],
        instance_name: str,
        runner: Callable[..., subprocess.Popen[str]]
        | Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        cwd: str | None = None,
        mode: str | None = None,
        project: str = "default",
        remote: str = "local",
        timeout: float | None = None,
        check: bool = False,
        **kwargs: Any,
    ) -> subprocess.Popen[Any] | subprocess.CompletedProcess[Any]:
        """Execute command in instance_name with specified runner.

        :param command: Command to execute in the instance.
        :param instance_name: Name of instance to execute in.
        :param cwd: Optional current working directory for command.
        :param mode: Override terminal mode Valid options include: "auto",
            "interactive", "non-interactive". lxd default is "auto".
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.
        :param runner: Execution function to invoke, e.g. subprocess.run or
            Popen.  First argument is finalized command with the attached
            kwargs.
        :param timeout: Timeout (in seconds) for the command. Only used when
            runner is subprocess.run.
        :param check: Raise an exception if the command fails. Only used when
            runner is subprocess.run.
        :param kwargs: Additional kwargs for runner.

        :returns: Runner's instance.

        :raises subprocess.CalledProcessError: if command fails and check is True.
        """
        final_cmd = [
            str(self.lxc_path),
            "--project",
            project,
            "exec",
            f"{remote}:{instance_name}",
        ]

        if cwd is not None:
            final_cmd.extend(["--cwd", cwd])

        if mode is not None:
            final_cmd.extend(["--mode", mode])

        final_cmd += ["--", *command]

        logger.debug("Executing in container: %s", shlex.join(final_cmd))

        if runner is subprocess.run:
            return runner(final_cmd, timeout=timeout, check=check, **kwargs)

        ignored: list[str] = []
        if timeout is not None:
            ignored.append("timeout")
        if check:
            ignored.append("check")
        if ignored:
            warnings.warn(
                f"Ignoring {' and '.join(ignored)}: only used when the runner is "
                f"subprocess.run, not {runner!r}.",
                stacklevel=2,
            )

        return runner(final_cmd, **kwargs)

    def file_pull(
        self,
        *,
        instance_name: str,
        source: pathlib.PurePath,
        destination: pathlib.Path,
        create_dirs: bool = False,
        recursive: bool = False,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Retrieve file from instance_name.

        :param instance_name: Name of instance.
        :param source: Path in environment to pull.
        :param destination: Path in host to write to.
        :param create_dirs: Create any directories necessary.
        :param recursive: Recursively transfer files.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = [
            "file",
            "pull",
            f"{remote}:{instance_name}{source.as_posix()}",
            destination.as_posix(),
        ]

        if create_dirs:
            command.append("--create-dirs")

        if recursive:
            command.append("--recursive")

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=(
                    f"Failed to pull file {source.as_posix()!r}"
                    f" from instance {instance_name!r}."
                ),
                details=errors.details_from_called_process_error(error),
            ) from error

    def file_push(  # noqa: PLR0913, too many arguments
        self,
        *,
        instance_name: str,
        source: pathlib.Path,
        destination: pathlib.PurePath,
        create_dirs: bool = False,
        recursive: bool = False,
        gid: int | None = None,
        uid: int | None = None,
        mode: str | None = None,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Create file with content and file mode.

        :param instance_name: Name of instance to push file to.
        :param source: Path in host to push.
        :param destination: Path in environment to write to.
        :param create_dirs: Create any directories necessary.
        :param recursive: Recursively transfer files.
        :param gid: Optional gid to set on push (lxd's default is -1).
        :param uid: Optional uid to set on push (lxd's default is -1).
        :param mode: Optional file mode to set on file.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = [
            "file",
            "push",
            source.as_posix(),
            f"{remote}:{instance_name}{destination.as_posix()}",
        ]

        if create_dirs:
            command.append("--create-dirs")

        if recursive:
            command.append("--recursive")

        if mode is not None:
            command.append(f"--mode={mode}")

        if gid is not None:
            command.append(f"--gid={gid}")

        if uid is not None:
            command.append(f"--uid={uid}")

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=(
                    f"Failed to push file {source.as_posix()!r}"
                    f" to instance {instance_name!r}."
                ),
                details=errors.details_from_called_process_error(error),
            ) from error

    def has_image(
        self,
        image_name: str,
        *,
        project: str = "default",
        remote: str = "local",
    ) -> bool:
        """Check if image with given alias name is present.

        :param image_name: Name of image alias.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.
        """
        image_list = self.image_list(project=project, remote=remote)

        for image in image_list:
            for alias in image["aliases"]:
                if image_name == alias["name"]:
                    return True

        return False

    def info(
        self,
        *,
        instance_name: str | None = None,
        project: str = "default",
        remote: str = "local",
    ) -> dict[str, Any]:
        """Show instance or server information.

        :param instance_name: Optional instance name.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        if instance_name is None:
            instance_name = ""

        command = ["info", remote + ":" + instance_name]

        try:
            proc = self._run_lxc(
                command, capture_output=True, text=True, project=project
            )
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to get info for remote {remote!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

        try:
            return load_yaml_flat(proc.stdout)
        except yaml.YAMLError as error:
            raise LXDError(
                brief="Failed to parse lxc info.",
                details=(
                    f"* Command that failed: {shlex.join(proc.args)!r}\n"
                    f"* Command output: {proc.stdout!r}"
                ),
            ) from error

    def _retry_forkstart_launch(
        self,
        *,
        instance_name: str,
        project: str,
        remote: str,
    ) -> None:
        """Recover from a launch that created the instance but failed in forkstart."""
        # Creation succeeded, so retry starting rather than launching
        # again, which would fail because the instance already exists.
        self._wait_for_stopped(
            instance_name=instance_name, project=project, remote=remote
        )
        time.sleep(START_RETRY_BACKOFF)
        try:
            self.start(instance_name=instance_name, project=project, remote=remote)
        except LXDError as start_error:
            raise LXDError(
                brief=f"Failed to launch instance {instance_name!r}.",
                details=start_error.details,
            ) from start_error

    def launch(
        self,
        *,
        instance_name: str,
        image: str,
        image_remote: str,
        config_keys: dict[str, str] | None = None,
        ephemeral: bool = False,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Launch instance.

        :param instance_name: Name of instance to launch.
        :param image: Name of image to use.
        :param image_remote: Name of image's remote.
        :param config_keys: Configuration keys to set.
        :param ephemeral: Use ephemeral instance.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        _default_instance_metadata: dict[str, str] = {
            "user.craft_providers.status": ProviderInstanceStatus.STARTING.value,
            "user.craft_providers.timer": datetime.now(timezone.utc).isoformat(),
            "user.craft_providers.pid": str(os.getpid()),
        }
        retry_count: int = 0
        if config_keys:
            config_keys = config_keys.copy()
            config_keys.update(_default_instance_metadata)
        else:
            config_keys = _default_instance_metadata

        command = ["launch", f"{image_remote}:{image}", f"{remote}:{instance_name}"]

        if ephemeral:
            command.append("--ephemeral")

        for config_key in [f"{k}={v}" for k, v in config_keys.items()]:
            command.extend(["--config", config_key])

        # The total times of retrying to launch the same instance per craft-providers.
        # If parallel lxc failed, the bad instance will be deleted by the lock holder
        # or any other craft-providers, and the lock will be released.
        # However, the new instance lock could be held by any craft-providers.
        # This is used to avoid lock holder dead and all others are blocked.
        while retry_count < MAX_RETRIES:
            try:
                # Try to launch instance
                self._run_lxc(
                    command,
                    capture_output=True,
                    stdin=StdinType.INTERACTIVE,
                    project=project,
                )
            except subprocess.CalledProcessError as error:
                logger.debug(
                    "Failed to launch instance %s, retrying %s.",
                    instance_name,
                    retry_count,
                )
                logger.debug(str(error))
                stderr_text = (error.stderr or b"").decode(errors="replace")
                if "forkstart" in stderr_text:
                    self._retry_forkstart_launch(
                        instance_name=instance_name,
                        project=project,
                        remote=remote,
                    )
                    return
                if retry_count < MAX_RETRIES - 1 and any(
                    msg in stderr_text for msg in _TRANSIENT_LAUNCH_IMAGE_ERRORS
                ):
                    retry_count += 1
                    time.sleep(START_RETRY_BACKOFF * retry_count)
                    continue
                # Ignore first 3 failed "create" or "start" attempts that other craft-providers
                # are creating the same instance.
                # LXD: Instance is busy running a "create" or "start" operation
                if retry_count >= MAX_RETRIES - 1 or (
                    error.stderr
                    and all(
                        state not in error.stderr.decode()
                        for state in ('"create"', '"start"')
                    )
                ):
                    raise LXDError(
                        brief=f"Failed to launch instance {instance_name!r}.",
                        details=errors.details_from_called_process_error(error),
                    ) from error
            else:
                # Success launching instance, we hold the instance lock
                logger.debug("Successfully launched instance %s.", instance_name)
                return

            # Maybe race condition, check if the instance is preparing by others.
            logger.debug(
                "Failed to launch instance %s, checking status.", instance_name
            )
            try:
                self.check_instance_status(
                    instance_name=instance_name, project=project, remote=remote
                )
            except LXDError:
                # Something went wrong. Delete the instance.
                with contextlib.suppress(LXDError):
                    # Ignore errors that someone else already deleted the instance
                    logger.debug("Deleting instance %s due to error.", instance_name)
                    self.delete(
                        instance_name=instance_name,
                        project=project,
                        remote=remote,
                        force=True,
                    )

                # Sleep for 10 seconds to avoid other delete new instance
                time.sleep(10)
            else:
                # Someone else succeeded creating the instance, just return
                return

            retry_count += 1

    def image_copy(
        self,
        *,
        image: str,
        image_remote: str,
        alias: str | None = None,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Copy image.

        :param instance_name: Optional instance name.
        :param alias: New alias to add to image.
        :param image: Image to copy.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["image", "copy", f"{image_remote}:{image}", f"{remote}:"]

        if alias is not None:
            command.append(f"--alias={alias}")

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to copy image {image!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def image_delete(
        self, *, image: str, project: str = "default", remote: str = "local"
    ) -> None:
        """Delete image.

        :param image: Image to delete.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["image", "delete", f"{remote}:{image}"]

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to delete image {image!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def image_list(
        self, *, project: str = "default", remote: str = "local"
    ) -> Sequence[dict[str, Any]]:
        """List images.

        :param project: Name of LXD project.
        :param remote: Name of LXD remote.
        """
        command = ["image", "list", f"{remote}:", "--format=yaml"]

        try:
            proc = self._run_lxc(
                command, capture_output=True, text=True, project=project
            )
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to list images for project {project!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

        try:
            return load_yaml_list(proc.stdout)
        except yaml.YAMLError as error:
            raise LXDError(
                brief="Failed to parse lxc image list.",
                details=(
                    f"* Command that failed: {shlex.join(proc.args)!r}\n"
                    f"* Command output: {proc.stdout!r}"
                ),
            ) from error

    def list(
        self,
        *,
        project: str = "default",
        remote: str = "local",
    ) -> Sequence[dict[str, Any]]:
        """List instances and their status.

        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :returns: List of containers and their info.

        :raises LXDError: on unexpected error.
        """
        command = ["list", f"{remote}:", "--format=yaml"]

        try:
            proc = self._run_lxc(
                command, capture_output=True, text=True, project=project
            )
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to list instances for project {project!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

        try:
            return load_yaml_list(proc.stdout)
        except yaml.YAMLError as error:
            raise LXDError(
                brief="Failed to parse lxc list.",
                details=(
                    f"* Command that failed: {shlex.join(proc.args)!r}\n"
                    f"* Command output: {proc.stdout!r}"
                ),
            ) from error

    def list_names(
        self, *, project: str = "default", remote: str = "local"
    ) -> builtins.list[str]:
        """List container names.

        A helper to get a list of container names from list().

        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :returns: List of container names.

        :raises LXDError: on unexpected error.
        """
        instances = self.list(project=project, remote=remote)

        try:
            return [i["name"] for i in instances]
        except KeyError as error:
            raise LXDError(
                brief="Failed to parse lxc list.",
                details=(f"* Data received from lxc list: {instances!r}"),
            ) from error

    def profile_edit(
        self,
        *,
        profile: str,
        config: dict[str, Any],
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Set profile configuration.

        :param profile: Name of profile.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["profile", "edit", f"{remote}:{profile}"]
        encoded_config = yaml.dump(config).encode()

        try:
            self._run_lxc(
                command, capture_output=True, project=project, input=encoded_config
            )
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to set profile {profile!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def profile_show(
        self, *, profile: str, project: str = "default", remote: str = "local"
    ) -> dict[str, Any]:
        """Get profile configuration.

        :param profile: Name of profile.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["profile", "show", f"{remote}:{profile}"]

        try:
            proc = self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to show profile {profile!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

        return load_yaml_flat(proc.stdout.decode())

    def project_create(self, *, project: str, remote: str = "local") -> None:
        """Create project.

        :param project: Name of LXD project to create.
        :param remote: Name of LXD remote to create project on.

        :raises LXDError: on unexpected error.
        """
        command = ["project", "create", f"{remote}:{project}"]

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            # handle the race condition where two processes check and
            # create the same project at the same time
            if project in self.project_list(remote=remote):
                logger.debug(
                    "Remote %s is present on second check, ignoring exception %s.",
                    project,
                    str(error),
                )
            else:
                raise LXDError(
                    brief=f"Failed to create project {project!r}.",
                    details=errors.details_from_called_process_error(error),
                ) from error

    def project_delete(self, *, project: str, remote: str = "local") -> None:
        """Delete project, if it exists.

        :param project: Name of LXD project to delete.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["project", "delete", f"{remote}:{project}"]

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to delete project {project!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def project_list(self, remote: str = "local") -> builtins.list[str]:
        """Get list of projects.

        :param remote: Name of LXD remote to query.

        :returns: List of project names.

        :raises LXDError: on unexpected error.
        """
        command = ["project", "list", f"{remote}:", "--format=yaml"]

        try:
            proc = self._run_lxc(command, capture_output=True, text=True)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to list projects on remote {remote!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

        try:
            projects = load_yaml_list(proc.stdout)
            return sorted([p["name"] for p in projects])
        except (KeyError, yaml.YAMLError) as error:
            raise LXDError(
                brief="Failed to parse lxc project list.",
                details=(
                    f"* Command that failed: {shlex.join(proc.args)!r}\n"
                    f"* Command output: {proc.stdout!r}"
                ),
            ) from error

    def publish(
        self,
        *,
        instance_name: str,
        alias: str | None = None,
        force: bool = False,
        image_remote: str = "local",
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Publish image from instance.

        :param instance_name: Name of instance to publish image from.
        :param alias: New alias to define at target.
        :param force: Force publishing of image, even if container is running.
        :param image_remote: Name of remote to publish image to.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote instance is found on.

        :raises LXDError: on unexpected error.
        """
        command = ["publish", f"{remote}:{instance_name}", f"{image_remote}:"]

        if alias is not None:
            command.append(f"--alias={alias}")

        if force:
            command.append("--force")

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to publish image from {instance_name!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def remote_add(
        self, *, remote: str, addr: str, protocol: str = "simplestreams"
    ) -> None:
        """Add a public remote.

        :param remote: Name of remote to add.
        :param addr: Address of remote.
        :param protocol: Name of protocol ("simplestreams" or "lxd").

        :raises LXDError: on unexpected error.
        """
        command = ["remote", "add", remote, addr, f"--protocol={protocol}"]

        try:
            self._run_lxc(command, capture_output=True)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to add remote {remote!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def remote_list(self) -> dict[str, Any]:
        """Get list of remotes.

        :returns: dictionary with remote name mapping to config.
        """
        command = ["remote", "list", "--format=yaml"]

        try:
            proc = self._run_lxc(command, capture_output=True, text=True)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief="Failed to list remotes.",
                details=errors.details_from_called_process_error(error),
            ) from error

        try:
            return load_yaml_flat(proc.stdout)
        except yaml.YAMLError as error:
            raise LXDError(
                brief="Failed to parse lxc remote list.",
                details=(
                    f"* Command that failed: {shlex.join(proc.args)!r}\n"
                    f"* Command output: {proc.stdout!r}"
                ),
            ) from error

    def _start_with_retry(
        self,
        *,
        action: Literal["start", "restart"],
        instance_name: str,
        project: str,
        remote: str,
    ) -> None:
        """Start or restart an instance, retrying on transient forkstart errors.

        LXD occasionally fails to start an instance with a ``forkstart`` error
        for unknown, transient reasons (canonical/lxd#18857). Retrying usually
        succeeds, so these errors are retried up to ``MAX_RETRIES`` times. Any
        other error is raised immediately.

        :param action: The lxc command to run, either "start" or "restart".
        :param instance_name: Name of instance to start.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = [action, f"{remote}:{instance_name}"]

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                self._run_lxc(command, capture_output=True, project=project)
            except subprocess.CalledProcessError as error:
                stderr = (error.stderr or b"").decode(errors="replace").strip()
                if attempt >= MAX_RETRIES or "forkstart" not in stderr:
                    raise LXDError(
                        brief=f"Failed to {action} {instance_name!r}.",
                        details=errors.details_from_called_process_error(error),
                    ) from error
                logger.debug(
                    "Failed to %s instance %s (attempt %d/%d), retrying: %s",
                    action,
                    instance_name,
                    attempt,
                    MAX_RETRIES,
                    stderr,
                )
            else:
                return

            self._wait_for_stopped(
                instance_name=instance_name, project=project, remote=remote
            )
            time.sleep(START_RETRY_BACKOFF * attempt)
            # A failed restart leaves the instance stopped, and `lxc restart`
            # refuses to act on a stopped instance, so retry with `lxc start`.
            command = ["start", f"{remote}:{instance_name}"]

    def _wait_for_stopped(
        self, *, instance_name: str, project: str, remote: str
    ) -> None:
        """Wait for an instance to be stopped after a failed start.

        After a failed start, LXD can briefly report the instance as running
        (canonical/lxd#14042), so starting it again immediately would fail.
        Stops waiting if the status can't be read or doesn't become stopped
        within ``START_RETRY_POLL_TIMEOUT`` seconds, as the next start attempt
        will surface any real problem.

        :param instance_name: Name of instance.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.
        """

        def _is_stopped(_timeout: float) -> None:
            """Raise an error if the instance isn't stopped."""
            try:
                status = self.info(
                    instance_name=instance_name, project=project, remote=remote
                ).get("Status")
            except LXDError as error:
                # The instance may be gone (for example, an ephemeral instance
                # deleted on stop), so there is nothing to wait for.
                logger.debug(
                    "Failed to get status of instance %s: %s", instance_name, error
                )
                return
            if status != LXDInstanceState.STOPPED.value:
                raise LXDError(brief=f"Instance {instance_name!r} is {status}.")

        try:
            retry.retry_until_timeout(
                timeout=START_RETRY_POLL_TIMEOUT,
                retry_wait=START_RETRY_POLL_INTERVAL,
                func=_is_stopped,
            )
        except LXDError as error:
            logger.debug("Timed out waiting for instance to stop: %s", error)

    def start(
        self, *, instance_name: str, project: str = "default", remote: str = "local"
    ) -> None:
        """Start container.

        :param instance_name: Name of instance to start.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        self._start_with_retry(
            action="start", instance_name=instance_name, project=project, remote=remote
        )

    def restart(
        self, *, instance_name: str, project: str = "default", remote: str = "local"
    ) -> None:
        """Restart container.

        :param instance_name: Name of instance to restart.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        self._start_with_retry(
            action="restart",
            instance_name=instance_name,
            project=project,
            remote=remote,
        )

    def stop(
        self,
        *,
        instance_name: str,
        force: bool = False,
        timeout: int = -1,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Stop container.

        :param instance_name: Name of instance to stop.
        :param force: Force instance to stop.
        :param timeout: Timeout in seconds. -1 is no timeout.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = ["stop", f"{remote}:{instance_name}"]

        if force:
            command.append("--force")

        if timeout != -1:
            command.append(f"--timeout={timeout}")

        try:
            self._run_lxc(command, capture_output=True, project=project)
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief=f"Failed to stop {instance_name!r}.",
                details=errors.details_from_called_process_error(error),
            ) from error

    def check_instance_status(
        self,
        *,
        instance_name: str,
        project: str = "default",
        remote: str = "local",
    ) -> None:
        """Repeatedly check if an instance is ready until the function times out.

        If another process is setting up an instance, the instance's timer will keep
        incrementing. This function will wait until the other process finishes setting
        up the instance or times out and stops incrementing the timer. In the latter
        case, a timeout will occur after 60 seconds of the timer not being incremented.

        The possible status are:
        - None: Either the instance is downloading or old that this is not set.
        - STARTING: Instance is starting, the creation is successful. If it also STOPPED,
            then there could be a boot issue.
        - PREPARING: Instance is preparing, the boot is successful. If it also STOPPED,
            then the craft-providers or craft-app configuration / installation
            was interrupted or failed.
        - FINISHED: Instance is ready, all configuration and installation is successful.
            When it also STOPPED, then the instance is ready to be copied.

        :raises LXDError: If the instance is not ready.
        """
        instance_status: str | None = None
        instance_info: dict[str, Any] = {"Status": ""}
        start_time = time.monotonic()

        # 20 * 3 seconds = 1 minute no change in timer
        # The timer updates every 30 seconds, so a change within this window
        # indicates the other process is still active.
        timer_queue: deque[str] = deque(["-2", "-1"], maxlen=20)

        # retry until the instance's timer hasn't changed for the last 20 iterations
        while len(set(timer_queue)) > 1:
            logger.debug("Checking if instance is ready.")
            try:
                # Get instance info
                instance_info = self.info(
                    instance_name=instance_name, project=project, remote=remote
                )
                logger.debug("Instance info: %s", instance_info)

                # Get build status
                instance_status = self.config_get(
                    instance_name=instance_name,
                    key="user.craft_providers.status",
                    project=project,
                    remote=remote,
                )
                logger.debug("Instance status: %s", instance_status)

                timer = self.config_get(
                    instance_name=instance_name,
                    key="user.craft_providers.timer",
                    project=project,
                    remote=remote,
                )
                timer_queue.append(timer)
                logger.debug("Timer: %s", timer)
            except LXDError:
                # Keep retrying since the instance might not be ready yet
                # Max retry time is 10 minutes
                if time.monotonic() - 600 > start_time:
                    logger.debug("Instance %s max waiting time reached.", instance_name)
                    raise
                time.sleep(3)
                continue

            if (
                instance_status == ProviderInstanceStatus.FINISHED.value
                and instance_info["Status"] == LXDInstanceState.STOPPED.value
            ):
                logger.debug("Instance %s is ready.", instance_name)
                return

            logger.debug("Instance is not ready.")
            time.sleep(3)

        raise LXDError(brief="Timed out waiting for instance to be ready.")

    def is_pro_enabled(
        self,
        *,
        instance_name: str,
        project: str = "default",
        remote: str = "local",
    ) -> bool:
        """Check whether Pro is enabled on the instance.

        :param instance_name: Name of instance.

        :returns: True if instance is attached.
        """
        command = [
            "exec",
            f"{remote}:{instance_name}",
            "--",
            "pro",
            "api",
            "u.pro.status.is_attached.v1",
        ]

        try:
            proc = self._run_lxc(
                command, capture_output=True, check=False, project=project
            )
            if proc.returncode == 0:
                data = json.loads(proc.stdout)
                if data.get("result") == "success":
                    if data.get("data", {}).get("attributes", {}).get("is_attached"):
                        logger.debug("Managed instance is Pro enabled.")
                        return True
                    logger.debug("Managed instance is not Pro enabled.")
                    return False

                raise LXDError(
                    brief=f"Failed to get a successful response from `pro` command on {instance_name!r}.",
                )

            raise LXDError(
                brief=f"Ubuntu Pro Client is not installed on {instance_name!r}."
            )
        except json.JSONDecodeError as error:
            raise LXDError(
                brief=f"Failed to parse JSON response of `pro` command on {instance_name!r}.",
            ) from error

    def is_pro_installed(
        self,
        *,
        instance_name: str,
        project: str = "default",
        remote: str = "local",
    ) -> bool:
        """Check whether Ubuntu Pro Client is installed in the instance.

        :param instance_name: Name of instance.
        :param project: Name of LXD project.
        :param remote: Name of LXD remote.

        :raises LXDError: on unexpected error.
        """
        command = [
            "exec",
            f"{remote}:{instance_name}",
            "--",
            "pro",
            "version",
        ]
        try:
            self._run_lxc(
                command,
                capture_output=True,
                project=project,
            )

        except subprocess.CalledProcessError:
            logger.debug(f"Ubuntu Pro Client is not installed on {instance_name!r}.")
            return False
        else:
            logger.debug("Ubuntu Pro Client is installed in managed instance.")
            return True

    def get_server_version(self, remote: str = "local") -> str:
        """Get the version of the lxd server.

        Use over LXD.version when you need to get the server version but aren't root.

        :param remote: The LXD remote to get the version from.
        :raises LXDError: on unexpected error.
        """
        try:
            completed_process = self._run_lxc(
                ["query", f"{remote}:/1.0?public"], capture_output=True, text=True
            )
        except subprocess.CalledProcessError as error:
            raise LXDError(
                brief="Could not determine lxd version.",
                details=errors.details_from_called_process_error(error),
            ) from error
        import json  # noqa: PLC0415 (we seldom need this)

        try:
            result = json.loads(completed_process.stdout)
        except json.JSONDecodeError:
            raise LXDError(
                brief="Could not determine lxd version.",
                details="API did not return valid JSON",
                resolution="Ensure LXD is installed and running.",
            )
        version = result.get("environment", {}).get("server_version")
        if not version:
            raise LXDError(
                brief="Could not determine lxd version.",
                details="'environment.server_version' field missing from LXD info.",
                resolution="Ensure you have a new enough version of lxd installed.",
            )
        return cast(str, version)
