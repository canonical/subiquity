# Copyright 2015 Canonical, Ltd.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import asyncio
import functools
import glob
import json
import logging
import os
import pathlib
import shutil
import subprocess
import time
from contextlib import AsyncExitStack
from typing import (
    Any,
    Callable,
    Coroutine,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Self,
    Sequence,
    Union,
)

import attr
import pyudev
from curtin import swap
from curtin.storage_config import ptable_part_type_to_flag
from curtin.util import human2bytes

from subiquity.common.api.recoverable_error import RecoverableError
from subiquity.common.apidef import API
from subiquity.common.errorreport import ErrorReport, ErrorReportKind
from subiquity.common.os import read_ubuntu_info
from subiquity.common.storage import boot, gaps, labels, sizes
from subiquity.common.storage.actions import DeviceAction
from subiquity.common.storage.manipulator import StorageManipulator
from subiquity.common.storage.requirements import (
    Requirements,
    RequirementSeverity,
)
from subiquity.common.storage.spec import (
    FileSystemSpec,
    PartitionSpec,
    VolGroupSpec,
)
from subiquity.common.types.storage import (
    AddPartitionV2,
    Bootloader,
    CalculateEntropyRequest,
    CoreBootAvailabilityErrorKind,
    CoreBootEncryptionFeature,
    CoreBootEncryptionRequirement,
    CoreBootEncryptionSupportError,
    CoreBootFixAction,
    CoreBootFixActionArgs,
    CoreBootFixActionWithArgs,
    CoreBootFixEncryptionSupport,
    Disk,
    EntropyResponse,
    FirmwareType,
    GuidedCapability,
    GuidedChoiceV2,
    GuidedDisallowedCapability,
    GuidedDisallowedCapabilityReason,
    GuidedStorageResponseV2,
    GuidedStorageTarget,
    GuidedStorageTargetEraseInstall,
    GuidedStorageTargetManual,
    GuidedStorageTargetReformat,
    GuidedStorageTargetResize,
    GuidedStorageTargetUseGap,
    ModifyPartitionV2,
    ProbeStatus,
    RecoveryKey,
    ReformatDisk,
    SizingPolicy,
    StorageResponse,
    StorageResponseV2,
)
from subiquity.models.storage import (
    LVM_CHUNK_SIZE,
    ActionRenderMode,
    ArbitraryDevice,
)
from subiquity.models.storage import Disk as ModelDisk
from subiquity.models.storage import (
    LVM_LogicalVolume,
    LVM_VolGroup,
    MatchDirective,
    MiB,
    Partition,
    Raid,
    RecoveryKeyHandler,
    _Device,
    align_down,
    align_up,
    humanize_size,
)
from subiquity.server import casper, shutdown
from subiquity.server.autoinstall import AutoinstallError
from subiquity.server.controller import SubiquityController
from subiquity.server.controllers.source import SEARCH_DRIVERS_AUTOINSTALL_DEFAULT
from subiquity.server.snapd import types as snapdtypes
from subiquity.server.snapd.core_boot_installer import CoreBootInstallData
from subiquity.server.snapd.system_getter import SystemGetter, SystemsDirMounter
from subiquity.server.types import InstallerChannels
from subiquitycore.async_helpers import (
    SingleInstanceTask,
    TaskAlreadyRunningError,
    exclusive,
    schedule_task,
)
from subiquitycore.context import with_context
from subiquitycore.utils import arun_command, gen_zsys_uuid, run_command

log = logging.getLogger("subiquity.server.controllers.storage")
block_discover_log = logging.getLogger("block-discover")


# for translators: 'reason' is the reason FDE is unavailable.
system_defective_encryption_text = _(
    "TPM backed full-disk encryption is not available "
    'on this device (the reason given was "{reason}").'
)

system_multiple_volumes_text = _(
    "TPM backed full-disk encryption is not yet supported when "
    "the target spans multiple volumes."
)

system_non_gpt_text = _(
    "TPM backed full-disk encryption is only supported with a target volume "
    "partition table of GPT."
)


DRY_RUN_RESET_SIZE = 500 * MiB

AUTOINSTALL_LAYOUT_CAPABILITIES = {
    "lvm": (GuidedCapability.LVM, GuidedCapability.LVM_LUKS),
    "zfs": (GuidedCapability.ZFS, GuidedCapability.ZFS_LUKS_KEYSTORE),
    "btrfs": (GuidedCapability.BTRFS, GuidedCapability.BTRFS_LUKS),
}


class StorageRecoverableError(RecoverableError):
    produce_crash_report = False


class StorageInvalidUsageError(StorageRecoverableError):
    """Exception to raise when a storage endpoint is not properly used."""

    code = "storage-invalid-usage"
    title = _("Invalid use of storage endpoint")


class StorageConstraintViolationError(StorageRecoverableError):
    """Exception to raise when a constraint is violated at runtime.
    Examples:
     - not enough space on the disk to create a partition
     - requesting a boot configuration that is not supported by the hardware
    """

    code = "storage-constraint-violated"
    title = _("Storage constraint violated")


class StorageNotFoundError(StorageRecoverableError):
    """Exception to raise when a storage entity declared in a request (e.g., a
    disk, a partition, ...) is not found in the model."""

    code = "storage-not-found"
    title = _("Storage entity not found")


class IncompatibleLocationError(Exception):
    pass


# Filesystems an ESP can have: firmware reads it as FAT, and grub-install
# refuses an ESP with any other filesystem.
ESP_FSTYPES = frozenset({"fat", "fat12", "fat16", "fat32", "vfat"})


def check_esp_fstype(mount: str | None, fstype: str | None) -> None:
    if mount == "/boot/efi" and fstype not in ESP_FSTYPES:
        raise StorageInvalidUsageError(
            f"the ESP (/boot/efi) must be formatted as FAT, not {fstype}"
        )


@attr.s(auto_attribs=True)
class CapabilityInfo:
    allowed: List[GuidedCapability] = attr.Factory(list)
    disallowed: List[GuidedDisallowedCapability] = attr.Factory(list)

    def combine(self, other: "CapabilityInfo") -> None:
        for allowed_cap in other.allowed:
            if allowed_cap not in self.allowed:
                self.allowed.append(allowed_cap)
        seen_disallowed = set()
        new_disallowed = []
        for disallowed_cap in self.disallowed + other.disallowed:
            if disallowed_cap.capability in self.allowed:
                continue
            if disallowed_cap.capability in seen_disallowed:
                continue
            new_disallowed.append(disallowed_cap)
            seen_disallowed.add(disallowed_cap.capability)
        self.disallowed = new_disallowed
        self.allowed.sort()
        self.disallowed.sort()

    def copy(self) -> "CapabilityInfo":
        return CapabilityInfo(
            allowed=list(self.allowed), disallowed=list(self.disallowed)
        )

    def disallow_if(
        self,
        filter: Callable[[GuidedCapability], bool],
        reason: GuidedDisallowedCapabilityReason,
        message: Optional[str] = None,
        *,
        errors: list[CoreBootEncryptionSupportError] | None = None,
    ) -> None:
        new_allowed = []
        for cap in self.allowed:
            if filter(cap):
                self.disallowed.append(
                    GuidedDisallowedCapability(
                        capability=cap,
                        reason=reason,
                        message=message,
                        errors=errors,
                    )
                )
            else:
                new_allowed.append(cap)
        self.allowed = new_allowed

    def disallow_all(
        self,
        reason: GuidedDisallowedCapabilityReason,
        message: Optional[str] = None,
        *,
        errors: list[CoreBootEncryptionSupportError] | None = None,
    ) -> None:
        self.disallow_if(lambda cap: True, reason, message, errors=errors)


@attr.s(auto_attribs=True)
class VariationInfo:
    name: str
    label: Optional[str]
    capability_info: CapabilityInfo = attr.Factory(CapabilityInfo)
    min_size: Optional[int] = None
    system: Optional[snapdtypes.SystemDetails] = None
    needs_systems_mount: bool = False

    @property
    def available_kernel_components(self) -> List[str]:
        if not self.system.available_optional:
            return []
        kernels = self.system.model.snaps_of_type(snapdtypes.ModelSnapType.KERNEL)
        if len(kernels) != 1:
            return []
        return self.system.available_optional.components.get(kernels[0].name, [])

    @property
    def required_kernel_components(self) -> List[str]:
        if not self.system:
            return []
        kernels = self.system.model.snaps_of_type(snapdtypes.ModelSnapType.KERNEL)
        if len(kernels) != 1:
            return []
        return [
            name
            for name, component in (kernels[0].components or {}).items()
            if component.presence == snapdtypes.PresenceValue.REQUIRED
        ]

    def is_core_boot_classic(self) -> bool:
        return self.label is not None

    def is_valid(self) -> bool:
        return bool(self.capability_info.allowed)

    def is_core_boot_use_gap_compatible(self, gap: gaps.Gap) -> bool:
        [volume] = self.system.volumes.values()

        if not isinstance(gap.device, ModelDisk):
            return False

        disk = gap.device

        if disk.ptable is not None and disk.ptable != volume.schema:
            return False

        try:
            if disk._m.firmware_type._bootloader() != Bootloader.from_snapd(
                volume.bootloader
            ):
                return False
        except ValueError:
            # A bootloader that is not supported by Subiquity.
            return False

        # Now we check that all partitions defined in the gadget fit in the
        # gap.
        for struct, offset, size in volume.offsets_and_sizes():
            if not (gap.offset <= offset <= offset + size <= gap.offset + gap.size):
                return False

        return True

    def capability_info_for_gap(
        self,
        gap: gaps.Gap,
        install_min: int,
    ) -> CapabilityInfo:
        if gap is None:
            gap_size = 0
        else:
            gap_size = gap.size
        r = self.capability_info.copy()
        if self.is_core_boot_classic():
            if not self.is_core_boot_use_gap_compatible(gap):
                r.disallow_all(
                    reason=GuidedDisallowedCapabilityReason.INCOMPATIBLE_LOCATION,
                )
        # For TPM/FDE, is_core_boot_use_gap_compatible already checks if the
        # gap is big enough to fit all required partitions as defined by
        # gadget.yaml. However, the calculation for install_min is different so
        # let's also check for it.
        if gap_size < install_min:
            r.disallow_all(
                reason=GuidedDisallowedCapabilityReason.TOO_SMALL,
            )
        return r

    @classmethod
    def classic(cls, name: str, min_size: int) -> Self:
        return cls(
            name=name,
            label=None,
            min_size=min_size,
            capability_info=CapabilityInfo(
                allowed=[
                    GuidedCapability.DIRECT,
                    GuidedCapability.LVM,
                    GuidedCapability.LVM_LUKS,
                    GuidedCapability.ZFS,
                    GuidedCapability.ZFS_LUKS_KEYSTORE,
                    GuidedCapability.BTRFS,
                    GuidedCapability.BTRFS_LUKS,
                ]
            ),
        )

    @classmethod
    def dd(cls, name: str, min_size: int) -> Self:
        return cls(
            name=name,
            label=None,
            min_size=min_size,
            capability_info=CapabilityInfo(
                allowed=[
                    GuidedCapability.DD,
                ]
            ),
        )


def validate_pin_pass(
    passphrase_allowed: bool,
    pin_allowed: bool,
    passphrase: Optional[str],
    pin: Optional[str],
) -> None:
    if passphrase is not None and pin is not None:
        raise StorageInvalidUsageError("must supply at most one of pin and passphrase")
    if not pin_allowed and pin is not None:
        raise StorageInvalidUsageError("unexpected pin supplied")
    if not passphrase_allowed and passphrase is not None:
        raise StorageInvalidUsageError("unexpected passphrase supplied")

    if pin is not None and not pin.isdecimal():
        raise StorageInvalidUsageError("pin is a string of digits")


class StorageController(SubiquityController, StorageManipulator):
    endpoint = API.storage

    autoinstall_key = "storage"
    autoinstall_schema = {"type": "object"}  # ...
    model_name = "storage"

    _configured = False

    def __init__(self, app) -> None:
        self.ai_data: Optional[dict[str, Any]] = {}
        super().__init__(app)
        self.model.target = app.base_model.target
        if self.opts.dry_run and self.opts.firmware_type:
            name = self.opts.firmware_type.upper()
            self.model.firmware_type = getattr(FirmwareType, name)
        self.model.storage_version = self.opts.storage_version
        self._monitor: Optional[pyudev.Monitor] = None
        self._errors: dict[bool, tuple[Exception, ErrorReport]] = {}
        self._probe_once_task = SingleInstanceTask(
            self._probe_once, propagate_errors=False
        )
        self._probe_task = SingleInstanceTask(
            self._probe, propagate_errors=False, cancel_restart=False
        )
        self._examine_systems_task = SingleInstanceTask(self._examine_systems)
        # Identity of the proxy-restart task the current probe was started
        # for. None means the probe was started with no restart pending.
        self._examine_for_restart = None
        # A new source means the saved systems result is for a different
        # catalog entry.
        self._source_configured_count = 0
        self._examined_source_count = -1
        self.supports_resilient_boot = False
        self.app.hub.subscribe(
            (InstallerChannels.CONFIGURED, "source"),
            self._on_source_configured,
        )
        self.app.hub.subscribe(InstallerChannels.PRE_SHUTDOWN, self._pre_shutdown)
        self._variation_info: Dict[str, VariationInfo] = {}
        self._info: Optional[VariationInfo] = None
        self._system_getter = SystemGetter(self.app)
        self.core_boot_data: Optional[CoreBootInstallData] = None
        self._role_to_device: Dict[Union[str, snapdtypes.Role], _Device] = {}
        self._device_to_structure: Dict[_Device, snapdtypes.OnVolume] = {}
        self._pyudev_context: Optional[pyudev.Context] = None
        self.use_tpm: bool = False
        self.locked_probe_data: bool = False
        # If probe data come in while we are doing partitioning, store it in
        # this variable. It will be picked up on next reset.
        self.queued_probe_data: Optional[Dict[str, Any]] = None
        self.reset_partition_only: bool = False

        # If needed, this can be moved outside of the storage/filesystem stuff.
        self._probe_firmware_task = SingleInstanceTask(self._probe_firmware)

        # Pre-install error kinds that the user accepts (and that we should
        # automatically proceed past for unattended installs).
        self.accepted_errors: set[CoreBootAvailabilityErrorKind] = set()

    def is_core_boot_classic(self):
        return self._info.is_core_boot_classic()

    def use_snapd_install_api(self):
        return self.core_boot_data is not None

    def load_autoinstall_data(self, data):
        # Log disabled to prevent LUKS password leak
        # log.debug("load_autoinstall_data %s", data)
        # log.debug("self.ai_data = %s", data)
        self.ai_data = data

    # The identity and user-data section are optional if we are only installing
    # the reset partition, however the identity controller needs to know this
    # before the filesystem controller naturally sets this. So this is a
    # function to inspect the outcome early.
    # See: https://github.com/canonical/subiquity/pull/1965
    def is_reset_partition_only(self):
        storage_config = self.app.autoinstall_config.get(self.autoinstall_key, {})
        layout = storage_config.get("layout", {})
        return layout.get("reset-partition-only", False)

    def find_variations(
        self,
        *,
        core_boot_classic: bool | None = None,
        valid: bool | None = None,
        label: str | None | Literal[False] = False,
    ) -> Iterator[VariationInfo]:
        """Find the variations (from the currently configured source) matching
        the specified filters.
        When a filter is None - except for label - it means that the filter is
        disabled. For label, specifying None means to filter on variations that
        have no label. If you want to disable the label filter, use False instead."""
        for variation in self._variation_info.values():
            if (
                core_boot_classic is not None
                and variation.is_core_boot_classic() != core_boot_classic
            ):
                continue
            if valid is not None and variation.is_valid() != valid:
                continue
            if label is not False and variation.label != label:
                continue
            yield variation

    def find_allowed_capabilities(
        self, *, core_boot_classic=None
    ) -> Iterator[GuidedCapability]:
        for variation in self.find_variations(
            valid=True, core_boot_classic=core_boot_classic
        ):
            for cap in variation.capability_info.allowed:
                yield cap

    def _find_disallowed_errors(
        self, capability: GuidedCapability
    ) -> tuple[VariationInfo, list[CoreBootEncryptionSupportError] | None]:
        for variation in self.find_variations(
            core_boot_classic=capability.is_core_boot()
        ):
            for disallowed in variation.capability_info.disallowed:
                if capability.is_compatible_with(disallowed.capability):
                    return variation, disallowed.errors
        raise ValueError(
            f"{capability.name} (or a compatible one) is not disallowed in any variation"
        )

    def _proxy_restart_task(self):
        proxy = getattr(self.app.controllers, "Proxy", None)
        if proxy is None:
            return None
        return proxy.proxy_set_task

    @property
    def source_known(self):
        return self._source_configured_count > 0

    def _on_source_configured(self):
        self._source_configured_count += 1

    def _probe_matches(self, restart):
        return (
            self._examine_systems_task.task is not None
            and self._examine_for_restart is restart
            and self._examined_source_count == self._source_configured_count
        )

    def _start_systems_probe_for(self, restart):
        if self._probe_matches(restart):
            return
        self._examine_for_restart = restart
        self._examined_source_count = self._source_configured_count
        self._examine_systems_task.start_sync()

    def _maybe_start_systems_probe(self):
        if not self.source_known:
            return
        restart = self._proxy_restart_task()
        if restart is not None and not restart.done():
            return
        self._start_systems_probe_for(restart)

    def _systems_probe_is_current(self):
        restart = self._proxy_restart_task()
        if restart is not None and not restart.done():
            return False
        return self._probe_matches(restart)

    async def _ensure_systems_probed(self):
        # A finished task returns at once; a failed one raises here too.
        # The loop matters when a storage request overlaps a restart.
        while True:
            restart = self._proxy_restart_task()
            if restart is None:
                break
            await restart
            if self._proxy_restart_task() is restart:
                break
        self._maybe_start_systems_probe()
        await self._examine_systems_task.wait()

    async def configured(self):
        # set_info_capability() requires variations info to be populated, so
        # wait for it.
        await self._ensure_systems_probed()
        self._configured = True
        if self._info is None:
            self.set_info_for_capability(GuidedCapability.DIRECT)
        if (
            self.app.base_model.source.search_drivers
            is SEARCH_DRIVERS_AUTOINSTALL_DEFAULT
        ):
            self.app.base_model.source.search_drivers = not self.is_core_boot_classic()
        await super().configured()
        self.stop_monitor()

    def info_for_system(
        self,
        name: str,
        label: str,
        system: snapdtypes.SystemDetails,
        has_beta_entropy_check: bool,
    ) -> Optional[VariationInfo]:
        if len(system.volumes) > 1:
            log.error("Skipping uninstallable system: %s", system_multiple_volumes_text)
            return None

        [volume] = system.volumes.values()
        if volume.schema != "gpt":
            log.error("Skipping uninstallable system: %s", system_non_gpt_text)
            return None

        info = VariationInfo(
            name=name,
            label=label,
            system=system,
        )

        def disallowed_encryption(
            msg: str, errors: list[snapdtypes.AvailabilityCheckError] | None = None
        ) -> GuidedDisallowedCapability:
            GCDR = GuidedDisallowedCapabilityReason
            reason = GCDR.CORE_BOOT_ENCRYPTION_UNAVAILABLE

            if errors is not None:
                errs = [
                    CoreBootEncryptionSupportError.from_snapd(err) for err in errors
                ]
            else:
                errs = None

            return GuidedDisallowedCapability(
                capability=GuidedCapability.CORE_BOOT_ENCRYPTED,
                reason=reason,
                message=msg,
                errors=errs,
            )

        se = system.storage_encryption
        if se.support == snapdtypes.StorageEncryptionSupport.DEFECTIVE:
            info.capability_info.disallowed = [
                disallowed_encryption(
                    se.unavailable_reason, errors=se.availability_check_errors
                )
            ]
            return info

        offsets_and_sizes = list(volume.offsets_and_sizes())
        _structure, last_offset, last_size = offsets_and_sizes[-1]
        info.min_size = last_offset + last_size

        if se.support == snapdtypes.StorageEncryptionSupport.DISABLED:
            info.capability_info.allowed = [GuidedCapability.CORE_BOOT_UNENCRYPTED]
            msg = _("TPM backed full-disk encryption has been disabled")
            info.capability_info.disallowed = [disallowed_encryption(msg)]
        elif se.support == snapdtypes.StorageEncryptionSupport.UNAVAILABLE:
            info.capability_info.allowed = [GuidedCapability.CORE_BOOT_UNENCRYPTED]
            info.capability_info.disallowed = [
                disallowed_encryption(
                    se.unavailable_reason, errors=se.availability_check_errors
                )
            ]
        elif not has_beta_entropy_check:
            info.capability_info.allowed = [GuidedCapability.CORE_BOOT_UNENCRYPTED]
            msg = _("snapd version is too old, please refresh")
            info.capability_info.disallowed = [disallowed_encryption(msg)]
        else:
            if se.storage_safety == snapdtypes.StorageSafety.ENCRYPTED:
                info.capability_info.allowed = [GuidedCapability.CORE_BOOT_ENCRYPTED]
            elif se.storage_safety == snapdtypes.StorageSafety.PREFER_ENCRYPTED:
                info.capability_info.allowed = [
                    GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED
                ]
            elif se.storage_safety == snapdtypes.StorageSafety.PREFER_UNENCRYPTED:
                info.capability_info.allowed = [
                    GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED
                ]

        return info

    def _maybe_disable_encryption(self, info: VariationInfo) -> None:
        if self.model.firmware_type != FirmwareType.UEFI:
            log.debug("Disabling core boot based install options on non-UEFI system")
            info.capability_info.disallow_if(
                lambda cap: cap.is_core_boot(),
                GuidedDisallowedCapabilityReason.NOT_UEFI,
                _("Enhanced secure boot options only available on UEFI systems."),
            )
        search_drivers = self.app.base_model.source.search_drivers
        if search_drivers is not SEARCH_DRIVERS_AUTOINSTALL_DEFAULT and search_drivers:
            has_nvidia_component = False
            for component_name in (
                info.available_kernel_components + info.required_kernel_components
            ):
                if "nvidia" in component_name:
                    has_nvidia_component = True
            if not has_nvidia_component:
                log.debug(
                    "Disabling core boot based install options as third-party "
                    "drivers selected"
                )
                info.capability_info.disallow_if(
                    lambda cap: cap.is_core_boot(),
                    GuidedDisallowedCapabilityReason.THIRD_PARTY_DRIVERS,
                    _(
                        "Enhanced secure boot options cannot currently install "
                        "third party drivers."
                    ),
                )

    async def _examine_systems(self) -> None:
        self._variation_info.clear()
        catalog_entry = self.app.base_model.source.current

        try:
            has_beta_entropy_check = await self.app.snapdinfo.has_beta_entropy_check()
        except ValueError as exc:
            log.debug(
                "cannot check if snapd has beta entropy check, assuming yes: %s", exc
            )
            has_beta_entropy_check = True

        for name, variation in catalog_entry.variations.items():
            system = None
            label = variation.snapd_system_label
            if label is not None:
                # We do not want to unconditionally propagate cancellation to
                # _system_getter.get. If it gets cancelled during its critical
                # section, it won't be able to properly clean up after itself
                # (see LP: #2084032).
                # Therefore we use an asyncio.Task (coupled with
                # asyncio.shield) so we can prevent propagation.
                in_critical_section = asyncio.Event()
                task = asyncio.create_task(
                    self._system_getter.get(
                        name,
                        label,
                        source_id=catalog_entry.id,
                        started_event=in_critical_section,
                    )
                )
                try:
                    system, in_live_layer = await asyncio.shield(task)
                except asyncio.CancelledError:
                    if not in_critical_section.is_set():
                        # Just to make sure we don't end up with a large queue of
                        # _system_getter.get() tasks.
                        task.cancel()
                    # _system_getter.get is marked async_helpers.exclusive
                    # so it should be safe to let it finish "unsupervised" even
                    # though it might be called again concurrently.
                    raise

                if system is None:
                    # The snapd system referenced by this variation's label
                    # could not be found on the source, which means the ISO
                    # is broken; skip it rather than mis-handling it as a
                    # classic/dd variation.
                    # See LP: #2167127
                    log.warning(
                        "ignoring variation [%s] because the snapd system"
                        " with label [%s] is missing",
                        name,
                        label,
                    )
                    continue

            log.debug("got system %s for variation %s", system, name)

            if system is not None and len(system.volumes) > 0:
                if not self.app.opts.enhanced_secureboot:
                    log.debug("Not offering enhanced_secureboot: commandline disabled")
                    continue
                info = self.info_for_system(
                    name, label, system, has_beta_entropy_check=has_beta_entropy_check
                )
                if info is None:
                    continue
                if not in_live_layer:
                    info.needs_systems_mount = True
                self._maybe_disable_encryption(info)
            elif catalog_entry.type.startswith("dd-"):
                min_size = variation.size
                info = VariationInfo.dd(name=name, min_size=min_size)
            else:
                info = VariationInfo.classic(name=name, min_size=variation.size)
            self._variation_info[name] = info

    @with_context()
    async def apply_autoinstall_config(self, context=None):
        await self._start_task
        await self._probe_task.wait()
        await self._probe_firmware_task.wait()
        await self._ensure_systems_probed()
        if False in self._errors:
            raise self._errors[False][0]
        if True in self._errors:
            raise self._errors[True][0]
        if self.ai_data is None:
            # If there are any classic variations, we default that.
            if any(
                not variation.is_core_boot_classic()
                for variation in self._variation_info.values()
                if variation.is_valid()
            ):
                self.ai_data = {
                    "layout": {
                        "name": "lvm",
                    },
                }
            else:
                self.ai_data = {
                    "layout": {
                        "name": "hybrid",
                    },
                }
        await self.convert_autoinstall_config(context=context)
        if self.reset_partition_only:
            return
        for r in Requirements.all():
            if r.severity == RequirementSeverity.BLOCKING and r.is_violated(self.model):
                raise AutoinstallError(
                    _(
                        "autoinstall config did not match requirement {kind}: {msg}"
                    ).format(
                        kind=r.guidance_message_kind.name,
                        msg=r.guidance_message_kind.value,
                    )
                )

    def update_devices(self, device_map):
        for action in self.model._actions:
            path = device_map.get(action.id)
            if path is not None:
                log.debug("recording path %r for device %s", path, action.id)
                action.path = path
                if action in self._device_to_structure:
                    self._device_to_structure[action].device = path

    def guided_direct(self, gap):
        spec = FileSystemSpec(fstype="ext4", mount="/")
        self.create_partition(device=gap.device, gap=gap, spec=spec)

    def guided_dd(self, disk: ModelDisk):
        self.model.dd_target = disk

    def _get_passphrase_and_recovery_key(
        self,
        choice: GuidedChoiceV2,
        *,
        recovery_key_default_suffix: str,
    ) -> tuple[Optional[str], Optional[RecoveryKeyHandler]]:
        """Return the passphrase and recovery key handler from choice."""
        if choice.recovery_key and not choice.password:
            raise StorageInvalidUsageError(
                "Cannot have a recovery key without encryption"
            )
        recovery_key = RecoveryKeyHandler.from_post_data(
            choice.recovery_key, default_suffix=recovery_key_default_suffix
        )
        return choice.password, recovery_key

    def guided_lvm(self, gap, choice: GuidedChoiceV2):
        device = gap.device
        part_align = device.alignment_data().part_align
        bootfs_size = align_up(sizes.get_bootfs_size(gap.size), part_align)
        gap_boot, gap_rest = gap.split(bootfs_size)
        fs_spec = FileSystemSpec(fstype="ext4", mount="/boot")
        self.create_partition(device, gap_boot, fs_spec)
        part = self.create_partition(device, gap_rest, FileSystemSpec(fstype=None))

        vg_name = "ubuntu-vg"
        i = 0
        while self.model._one(type="lvm_volgroup", name=vg_name) is not None:
            i += 1
            vg_name = "ubuntu-vg-{}".format(i)
        spec = VolGroupSpec(name=vg_name, devices=set([part]))
        passphrase, recovery_key = self._get_passphrase_and_recovery_key(
            choice, recovery_key_default_suffix=f"recovery-key-{vg_name}.txt"
        )
        if passphrase is not None:
            spec["passphrase"] = passphrase
        if recovery_key is not None:
            spec["recovery-key"] = recovery_key

        vg = self.create_volgroup(spec)
        if choice.sizing_policy == SizingPolicy.SCALED:
            lv_size = sizes.scaled_rootfs_size(vg.size)
            lv_size = align_down(lv_size, LVM_CHUNK_SIZE)
        elif choice.sizing_policy == SizingPolicy.ALL:
            lv_size = vg.size
        else:
            raise StorageInvalidUsageError(
                f"Unhandled size policy {choice.sizing_policy}"
            )
        log.debug(f"lv_size {lv_size} for {choice.sizing_policy}")
        self.create_logical_volume(
            vg=vg,
            spec=dict(
                size=lv_size,
                name="ubuntu-lv",
                fstype="ext4",
                mount="/",
            ),
        )
        self.model.load_or_generate_recovery_keys()
        self.model.expose_recovery_keys()

    def guided_zfs(self, gap, choice: GuidedChoiceV2):
        device = gap.device
        part_align = device.alignment_data().part_align
        bootfs_size = align_up(sizes.get_bootfs_size(gap.size), part_align)
        gap_boot, gap_rest = gap.split(bootfs_size)
        bpart = self.create_partition(device, gap_boot, FileSystemSpec(fstype=None))
        encryption_style = None
        if encrypted := choice.password is not None:
            encryption_style = "luks_keystore"

        avail = gap_rest.size - self._info.min_size
        swap_size = align_down(swap.suggested_swapsize(avail=avail), part_align)
        if swap_size > 0:
            gap_swap, gap = gap_rest.split(swap_size)
            if encrypted:
                part = self.create_partition(device, gap_swap, {})
                self.create_cryptoswap(part)
            else:
                self.create_partition(device, gap_swap, dict(fstype="swap"))
        else:
            gap = gap_rest
        rpart = self.create_partition(device, gap, FileSystemSpec(fstype=None))

        uuid = gen_zsys_uuid()

        rpool = self.create_zpool(
            rpart,
            "rpool",
            "/",
            canmount="off",
            encryption_style=encryption_style,
            key=choice.password,
        )
        rpool.create_zfs("ROOT", canmount="off", mountpoint="none")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}", mountpoint="/")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var", canmount="off")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/lib")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/lib/AccountsService")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/lib/apt")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/lib/dpkg")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/lib/NetworkManager")

        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/srv")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/usr", canmount="off")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/usr/local")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/games")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/log")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/mail")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/snap")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/spool")
        rpool.create_zfs(f"ROOT/ubuntu_{uuid}/var/www")

        userdata_uuid = gen_zsys_uuid()
        rpool.create_zfs("USERDATA", canmount="off", mountpoint="none")
        rpool.create_zfs(f"USERDATA/root_{userdata_uuid}", mountpoint="/root")
        rpool.create_zfs(f"USERDATA/home_{userdata_uuid}", mountpoint="/home")

        if Requirements.BOOT_EXT4.is_applicable(self.model):
            self.create_filesystem(bpart, FileSystemSpec(fstype="ext4", mount="/boot"))
        else:
            # Use a ZFS pool for /boot, like we used to always do.
            bpool = self.create_zpool(
                bpart, "bpool", "/boot", boot=True, canmount="off"
            )
            bpool.create_zfs("BOOT", canmount="off", mountpoint="none")
            bpool.create_zfs(f"BOOT/ubuntu_{uuid}", mountpoint="/boot")

    def guided_btrfs(self, gap, choice: GuidedChoiceV2):
        device = gap.device
        part_align = device.alignment_data().part_align
        bootfs_size = align_up(sizes.get_bootfs_size(gap.size), part_align)
        gap_boot, gap_rest = gap.split(bootfs_size)
        bootfs_spec = FileSystemSpec(fstype="ext4", mount="/boot")
        self.create_partition(device, gap_boot, bootfs_spec)
        rootdev = self.create_partition(device, gap_rest, FileSystemSpec(fstype=None))

        passphrase, recovery_key = self._get_passphrase_and_recovery_key(
            choice, recovery_key_default_suffix="recovery-key-btrfs.txt"
        )
        rootdev = self.maybe_wrap_in_luks(
            rootdev, passphrase=passphrase, recovery_key=recovery_key
        )

        rootfs = self.create_filesystem(rootdev, FileSystemSpec(fstype="btrfs"))
        self.create_mounted_subvolume(
            rootfs, "@home", FileSystemSpec(mount="/home", options="subvol=@home")
        )
        self.create_mounted_subvolume(
            rootfs, "@", FileSystemSpec(mount="/", options="subvol=@")
        )

        self.model.load_or_generate_recovery_keys()
        self.model.expose_recovery_keys()

    @functools.singledispatchmethod
    def start_guided(self, target: GuidedStorageTarget, disk: ModelDisk) -> gaps.Gap:
        """Setup changes to the disk to prepare the gap that we will be
        doing a guided install into."""
        raise NotImplementedError(target)

    @start_guided.register
    def start_guided_reformat(
        self, target: GuidedStorageTargetReformat, disk: ModelDisk
    ) -> gaps.Gap:
        """Perform the reformat, and return the resulting gap."""
        in_use_parts = [p for p in disk.partitions() if p._is_in_use]
        if in_use_parts:
            for p in list(disk.partitions()):
                if not p._is_in_use:
                    self.delete_partition(p)
        else:
            self.reformat(disk, ptable=target.ptable, wipe="superblock-recursive")
        return gaps.largest_gap(disk)

    @start_guided.register
    def start_guided_use_gap(
        self, target: GuidedStorageTargetUseGap, disk: ModelDisk
    ) -> gaps.Gap:
        """Lookup the matching model gap."""
        return gaps.at_offset(disk, target.gap.offset)

    @start_guided.register
    def start_guided_resize(
        self, target: GuidedStorageTargetResize, disk: ModelDisk
    ) -> gaps.Gap:
        """Perform the resize of the target partition,
        and return the resulting gap."""
        partition = self.get_partition(disk, target.partition_number)
        part_align = disk.alignment_data().part_align
        new_size = align_up(target.new_size, part_align)
        if new_size > partition.size:
            raise StorageConstraintViolationError(
                f"Aligned requested size {new_size} too large"
            )
        partition.size = new_size
        partition.resize = True
        # Calculating where that gap will be can be tricky due to alignment
        # needs and the possibility that we may be splitting a logical
        # partition, which needs an extra 1MiB spacer.
        gap = gaps.after(disk, partition.offset)
        if gap is None:
            pgs = gaps.parts_and_gaps(disk)
            log.debug("gap not found after resize, pgs=%s", pgs)
            raise StorageConstraintViolationError(
                "failed to locate gap after resizing partition"
            )
        return gap

    @start_guided.register
    def start_guided_erase_install(
        self, target: GuidedStorageTargetEraseInstall, disk: ModelDisk
    ) -> gaps.Gap:
        """Remove the targeted partition and return the resulting gap. If
        there was free space before or after the partition being removed, it
        will be included in the returned gap. Therefore gap.offset and gap.size
        will not necessarily match partition.offset and partition.size."""
        if self.model.storage_version < 2:
            raise StorageInvalidUsageError(
                '"Erase and Install" requires storage version 2'
            )
        partition = self.get_partition(disk, target.partition_number)
        # Do not renumber logical partitions.
        # In this scenario we will create a new partition in the resulting gap
        # so the number of logical partitions should not change.
        self.delete_partition(
            partition, override_preserve=True, allow_renumbering=False
        )
        return gaps.find_gap_after_removal(disk, removed_partition=partition)

    def set_info_for_capability(self, capability: GuidedCapability):
        """Given a request for a capability, select the variation to use."""
        if capability == GuidedCapability.CORE_BOOT_ENCRYPTED:
            # If the request is for encryption, a variation with any
            # of these capabilities is OK:
            caps = {
                GuidedCapability.CORE_BOOT_ENCRYPTED,
                GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED,
                GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED,
            }
        elif capability == GuidedCapability.CORE_BOOT_UNENCRYPTED:
            # Similar if the request is for uncrypted
            caps = {
                GuidedCapability.CORE_BOOT_UNENCRYPTED,
                GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED,
                GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED,
            }
        else:
            # Otherwise, just look for what we were asked for.
            caps = {capability}
        for info in self._variation_info.values():
            if caps & set(info.capability_info.allowed):
                self._info = info
                return
        raise StorageConstraintViolationError(
            "could not find variation for {}".format(capability)
        )

    async def guided(
        self, choice: GuidedChoiceV2, reset_partition_only: bool = False
    ) -> None:
        choice.validate()

        self.model.dd_target = None
        if choice.capability == GuidedCapability.MANUAL:
            return

        self.model.guided_configuration = choice

        self.set_info_for_capability(choice.capability)

        disk = self.model._one(id=choice.target.disk_id)

        if self.is_core_boot_classic():
            if not self.app.opts.enhanced_secureboot:
                raise StorageConstraintViolationError(
                    "Not using enhanced_secureboot: disabled on commandline"
                )
            allowed_guided_types: tuple[type, ...] = (GuidedStorageTargetReformat,)
            if self.app.opts.experimental_use_gap_tpm_fde:
                allowed_guided_types = (
                    GuidedStorageTargetReformat,
                    GuidedStorageTargetUseGap,
                )
            assert isinstance(choice.target, allowed_guided_types)
            self.use_tpm = choice.capability.is_tpm_backed()
            await self.guided_core_boot(disk, choice)
            return

        gap = self.start_guided(choice.target, disk)
        if DeviceAction.TOGGLE_BOOT in DeviceAction.supported(disk):
            self.add_boot_disk(disk)
        # find what's left of the gap after adding boot
        gap = gap.within()
        if gap is None:
            raise StorageConstraintViolationError(
                "failed to locate gap after adding boot"
            )

        if choice.reset_partition:
            if choice.reset_partition_size is not None:
                part_align = disk.alignment_data().part_align
                reset_size = align_up(choice.reset_partition_size, part_align)
            elif self.app.opts.dry_run:
                reset_size = DRY_RUN_RESET_SIZE
            else:
                cp = await arun_command(["du", "-sb", "/cdrom"])
                reset_size = int(cp.stdout.strip().split()[0])
                reset_size = align_up(int(reset_size * 1.10), 256 * MiB)
            reset_gap, gap = gap.split(reset_size)
            self.model.reset_partition = self.create_partition(
                device=reset_gap.device,
                gap=reset_gap,
                spec={"fstype": "fat32"},
                flag="msftres",
            )
            self.reset_partition_only = reset_partition_only
            if reset_partition_only:
                for mount in self.model._all(type="mount"):
                    self.delete_mount(mount)
                self.model.target = self.app.base_model.target = None
                return

        if choice.capability.is_lvm():
            self.guided_lvm(gap, choice)
        elif choice.capability.is_zfs():
            self.guided_zfs(gap, choice)
        elif choice.capability.is_btrfs():
            self.guided_btrfs(gap, choice)
        elif choice.capability == GuidedCapability.DIRECT:
            self.guided_direct(gap)
        elif choice.capability == GuidedCapability.DD:
            self.guided_dd(disk)
        else:
            raise StorageInvalidUsageError("cannot process capability")

    async def _probe_response(self, wait, resp_cls):
        # Wait for both probing tasks to be finished.
        for task in self._probe_task, self._probe_firmware_task:
            if not task.done():
                if wait:
                    await self._start_task
                    await task.wait()
                else:
                    return resp_cls(status=ProbeStatus.PROBING)
        if True in self._errors:
            return resp_cls(
                status=ProbeStatus.FAILED, error_report=self._errors[True][1].ref()
            )
        if wait:
            await self._ensure_systems_probed()
        elif (
            not self._systems_probe_is_current()
            or not self._examine_systems_task.done()
        ):
            self._maybe_start_systems_probe()
            return resp_cls(status=ProbeStatus.PROBING)
        return None

    def full_probe_error(self):
        if False in self._errors:
            return self._errors[False][1].ref()
        else:
            return None

    def _done_response(self):
        return StorageResponse(
            status=ProbeStatus.DONE,
            firmware_type=self.model.firmware_type,
            # Temporary, for backward compatibility
            bootloader=self.model.firmware_type,
            error_report=self.full_probe_error(),
            orig_config=self.model._orig_config,
            config=self.model._render_actions(mode=ActionRenderMode.FOR_API),
            dasd=self.model._probe_data.get("dasd", {}),
            storage_version=self.model.storage_version,
        )

    async def GET(
        self, wait: bool = False, use_cached_result: bool = False
    ) -> StorageResponse:
        if not use_cached_result:
            probe_resp = await self._probe_response(wait, StorageResponse)
            if probe_resp is not None:
                return probe_resp
        return self._done_response()

    async def POST(self, config: list):
        log.debug(config)
        self.model._actions = self.model._actions_from_config(
            config, blockdevs=self.model._probe_data["blockdev"], is_probe_data=False
        )
        self.model.load_or_generate_recovery_keys()
        self.model.expose_recovery_keys()
        await self.configured()

    def potential_boot_disks(
        self, check_boot=True, with_reformatting=False
    ) -> list[ModelDisk | Raid]:
        disks: list[ModelDisk | Raid] = []
        for raid in self.model._all(type="raid"):
            if check_boot and not boot.can_be_boot_device(
                raid, with_reformatting=with_reformatting
            ):
                continue
            disks.append(raid)
        for disk in self.model._all(type="disk"):
            if check_boot and not boot.can_be_boot_device(
                disk, with_reformatting=with_reformatting
            ):
                continue
            cd = disk.constructed_device()
            if isinstance(cd, Raid):
                can_be_boot = False
                for v in cd._subvolumes:
                    if check_boot and boot.can_be_boot_device(
                        v, with_reformatting=with_reformatting
                    ):
                        can_be_boot = True
                if can_be_boot:
                    continue
            disks.append(disk)
        return [d for d in disks]

    async def guided_core_boot(self, disk: ModelDisk, choice: GuidedChoiceV2):
        if self._info.needs_systems_mount:
            await SystemsDirMounter(self.app, self._info.name).mount()
        # Formatting for a core boot classic system relies on some curtin
        # features that are only available with v2 partitioning.
        self.model.storage_version = 2
        [volume] = self._info.system.volumes.values()
        on_volume = snapdtypes.OnVolume.from_volume(volume)
        self.core_boot_data = CoreBootInstallData(
            info=self._info,
            on_volume=on_volume,
            volumes_auth=snapdtypes.VolumesAuth.from_choice(choice),
        )

        if isinstance(choice.target, GuidedStorageTargetUseGap):
            for part_or_gap in gaps.parts_and_gaps(disk):
                if not isinstance(part_or_gap, gaps.Gap):
                    continue
                gap = part_or_gap
                # Maybe we want to be more forgiving here and accept if the
                # requested gap is contained inside an actual gap.
                if (
                    gap.offset == choice.target.gap.offset
                    and gap.size == choice.target.gap.size
                ):
                    break
            else:
                raise RuntimeError("cannot find matching gap")

            if not self._info.is_core_boot_use_gap_compatible(gap):
                raise IncompatibleLocationError
        elif isinstance(choice.target, GuidedStorageTargetReformat):
            # We used to try to preserve existing partitions that matched
            # the volume structure by offset, size and type. This was
            # removed as it added complexity and was a source of bugs
            # (LP: #2166668). We now always reformat the disk and recreate
            # all partitions from the volume structure instead.
            self.reformat(disk, on_volume.schema)
        else:
            raise RuntimeError(
                "only reformat (and experimental use-gap) are supported for TPM/FDE"
            )

        for structure, offset, size in on_volume.offsets_and_sizes():
            if (
                structure.role == snapdtypes.Role.SYSTEM_DATA
                and structure == on_volume.structure[-1]
            ):
                gap = gaps.at_offset(disk, offset)
                size = gap.size
            part = self.model.add_partition(
                disk, offset=offset, size=size, check_alignment=False
            )

            type_uuid = structure.gpt_part_type_uuid()
            if type_uuid:
                part.partition_type = type_uuid
                part.flag = ptable_part_type_to_flag(type_uuid)
            if structure.name:
                part.partition_name = structure.name
            if structure.filesystem:
                part.wipe = "superblock"
                self.delete_filesystem(part.fs())
                fs = self.model.add_filesystem(
                    part, structure.filesystem, label=structure.filesystem_label
                )
                if structure.role == snapdtypes.Role.SYSTEM_DATA:
                    self.model.add_mount(fs, "/")
                elif structure.role == snapdtypes.Role.SYSTEM_BOOT:
                    self.model.add_mount(fs, "/boot")
                elif part.flag == "boot":
                    part.grub_device = True
                    self.model.add_mount(fs, "/boot/efi")
            if structure.role != snapdtypes.Role.NONE:
                self._role_to_device[structure.role] = part
            self._device_to_structure[part] = structure

        disk._partitions.sort(key=lambda p: p.number)

    def apply_encrypted_devices(
        self, encrypted_devices: dict[str | snapdtypes.Role, str]
    ) -> None:
        """Update the storage model using the encrypted devices reported by
        snapd.
        """
        for role, enc_path in encrypted_devices.items():
            arb_device = ArbitraryDevice(m=self.model, path=enc_path)
            self.model._actions.append(arb_device)
            part = self._role_to_device[role]
            for fs in self.model._all(type="format"):
                if fs.volume == part:
                    fs.volume = arb_device

    async def has_rst_GET(self) -> bool:
        search = "/sys/module/ahci/drivers/pci:ahci/*/remapped_nvme"
        for remapped_nvme in glob.glob(search):
            with open(remapped_nvme, "r") as f:
                if int(f.read()) > 0:
                    return True
        return False

    async def has_bitlocker_GET(self) -> List[Disk]:
        """list of Disks that contain a partition that is BitLockered"""
        bitlockered_disks = []
        for disk in self.model.all_disks() + self.model.all_raids():
            for part in disk.partitions():
                fs = part.fs()
                if not fs:
                    continue
                fstype = fs.fstype
                if fstype == "BitLocker":
                    bitlockered_disks.append(disk)
                    break
        return [labels.for_client(disk) for disk in bitlockered_disks]

    def get_partition(self, disk, number) -> Partition:
        for p in disk.partitions():
            if p.number == number:
                return p
        raise StorageNotFoundError(f"Partition {number} on {disk.id} not found")

    def calculate_suggested_install_min(self):
        catalog_entry = self.app.base_model.source.current
        source_min = max(
            variation.size for variation in catalog_entry.variations.values()
        )
        align = max(
            (pa.part_align for pa in self.model._partition_alignment_data.values())
        )
        install_min = sizes.calculate_suggested_install_min(source_min, align)
        log.debug(f"suggested install minimum size: {humanize_size(install_min)}")
        return install_min

    async def get_v2_storage_response(self, model, wait, include_raid):
        probe_resp = await self._probe_response(wait, StorageResponseV2)
        if probe_resp is not None:
            return probe_resp
        if include_raid:
            disks = self.potential_boot_disks(with_reformatting=True)
        else:
            disks = model._all(type="disk")
        minsize = self.calculate_suggested_install_min()
        return StorageResponseV2(
            status=ProbeStatus.DONE,
            disks=[labels.for_client(d) for d in disks],
            need_root=not model.is_root_mounted(),
            need_boot=model.needs_bootloader_partition(),
            install_minimum_size=minsize,
            requirements=Requirements.for_client(model),
        )

    async def generate_recovery_key_GET(self) -> str:
        return self.model.generate_recovery_key()

    async def supports_nvme_tcp_booting_GET(self, wait: bool = False) -> Optional[bool]:
        if self.model.opt_supports_nvme_tcp_booting is not None:
            # No need to wait for the task to finish if the CLI arg is present.
            return self.model.supports_nvme_tcp_booting

        if wait:
            await self._probe_firmware_task.wait()

        if not self._probe_firmware_task.done():
            return None

        return self.model.supports_nvme_tcp_booting

    async def v2_GET(
        self,
        wait: bool = False,
        include_raid: bool = False,
    ) -> StorageResponseV2:
        return await self.get_v2_storage_response(self.model, wait, include_raid)

    async def v2_POST(self) -> StorageResponseV2:
        await self.configured()
        return await self.v2_GET()

    async def v2_orig_config_GET(self) -> StorageResponseV2:
        model = self.model.get_orig_model()
        return await self.get_v2_storage_response(model, False, False)

    async def v2_reset_POST(self) -> StorageResponseV2:
        log.info("Resetting Storage model")
        # From the API standpoint, it seems sound to set locked_probe_data back
        # to False after a reset. But in practise, v2_reset_POST can be called
        # during manual partitioning ; and we don't want to reenable automatic
        # loading of probe data. Going forward, this could be controlled by an
        # optional parameter maybe?
        if self.queued_probe_data is not None:
            log.debug("using newly obtained probe data")
            self.model.load_probe_data(self.queued_probe_data)
            self.queued_probe_data = None
        else:
            self.model.reset()
        return await self.v2_GET()

    async def v2_ensure_transaction_POST(self) -> None:
        self.locked_probe_data = True

    def get_classic_capabilities(self):
        classic_capabilities = set()
        for info in self._variation_info.values():
            if not info.is_valid():
                continue
            if not info.is_core_boot_classic():
                classic_capabilities.update(info.capability_info.allowed)
        return sorted(classic_capabilities)

    def _guided_has_enough_room_for_partitions(
        self,
        disk,
        *,
        resized_partition: Optional[Partition] = None,
        gap: Optional[gaps.Gap] = None,
    ) -> bool:
        """Check if we have enough room for all the primary partitions. This
        isn't failproof but should limit the number of TargetResize/UseGap
        scenarios that are suggested but can't be applied because we don't have
        enough room for partitions.
        """
        if (resized_partition is None) == (gap is None):
            raise ValueError("please specify either resized_partition or gap")

        new_primary_parts = 0
        if resized_partition is not None:
            install_to_logical = resized_partition.is_logical
        else:
            install_to_logical = gap.in_extended

        if not install_to_logical:
            new_primary_parts += 1

        boot_plan = boot.get_boot_device_plan(disk, resize_partition=resized_partition)
        new_primary_parts += boot_plan.new_partition_count()
        # In theory, there could be a recovery partition as well. Not sure
        # how to account for it since we don't know yet if one will be
        # requested.
        return new_primary_parts <= gaps.remaining_primary_partitions(
            disk, disk.alignment_data()
        )

    def use_gap_has_enough_room_for_partitions(self, disk, gap: gaps.Gap) -> bool:
        return self._guided_has_enough_room_for_partitions(disk, gap=gap)

    def resize_has_enough_room_for_partitions(self, disk, resized: Partition) -> bool:
        return self._guided_has_enough_room_for_partitions(
            disk, resized_partition=resized
        )

    def available_target_reformat_scenarios(
        self, install_min: int
    ) -> list[tuple[int, GuidedStorageTargetReformat]]:
        scenarios: list[tuple[int, GuidedStorageTargetReformat]] = []

        for disk in self.potential_boot_disks(with_reformatting=True):
            capability_info = CapabilityInfo()
            for variation in self._variation_info.values():
                gap = gaps.largest_gap(disk._reformatted())
                capability_info.combine(
                    variation.capability_info_for_gap(gap, install_min)
                )
            reformat = GuidedStorageTargetReformat(
                disk_id=disk.id,
                allowed=capability_info.allowed,
                disallowed=capability_info.disallowed,
            )
            scenarios.append((disk.size, reformat))
        return scenarios

    def available_use_gap_scenarios(
        self, install_min: int
    ) -> list[tuple[int, GuidedStorageTargetUseGap]]:
        scenarios: list[tuple[int, GuidedStorageTargetUseGap]] = []
        for disk in self.potential_boot_disks(with_reformatting=False):
            if disk.ptable == "unsupported":
                # In theory, this check is not needed since largest_gap will
                # return None. But let's make it obvious that we don't want to
                # deal with unsupported ptables.
                continue
            parts = [
                p
                for p in disk.partitions()
                if p.flag != "bios_grub" and not p._is_in_use
            ]
            if len(parts) < 1:
                # On an (essentially) empty disk, don't bother to offer it
                # with UseGap, as it's basically the same as the Reformat
                # case.
                continue
            gap = gaps.largest_gap(disk)
            if gap is None:
                # Do we return a reason here?
                continue
            if not self.use_gap_has_enough_room_for_partitions(disk, gap):
                log.error("skipping UseGap: not enough room for primary partitions")
                continue

            capability_info = CapabilityInfo()
            core_boot_classic = (
                None if self.opts.experimental_use_gap_tpm_fde else False
            )
            for variation in self.find_variations(core_boot_classic=core_boot_classic):
                capability_info.combine(
                    variation.capability_info_for_gap(gap, install_min)
                )
            api_gap = labels.for_client(gap)
            use_gap = GuidedStorageTargetUseGap(
                disk_id=disk.id,
                gap=api_gap,
                allowed=capability_info.allowed,
                disallowed=capability_info.disallowed,
            )
            scenarios.append((gap.size, use_gap))
        return scenarios

    def available_target_resize_scenarios(
        self, install_min: int
    ) -> list[tuple[int, GuidedStorageTargetResize]]:
        scenarios: list[tuple[int, GuidedStorageTargetResize]] = []

        for disk in self.potential_boot_disks(check_boot=False):
            if disk.ptable == "unsupported":
                continue
            part_align = disk.alignment_data().part_align
            for partition in disk.partitions():
                if partition._is_in_use:
                    continue
                vals = sizes.calculate_guided_resize(
                    partition.estimated_min_size,
                    partition.size,
                    install_min,
                    part_align=part_align,
                )
                if vals is None:
                    # Return a reason here
                    continue
                if not boot.can_be_boot_device(
                    disk, resize_partition=partition, with_reformatting=False
                ):
                    # Return a reason here
                    continue

                if not self.resize_has_enough_room_for_partitions(disk, partition):
                    log.error(
                        "skipping TargetResize: not enough room for primary partitions"
                    )
                    continue

                resize = GuidedStorageTargetResize.from_recommendations(
                    partition, vals, allowed=self.get_classic_capabilities()
                )
                scenarios.append((vals.install_max, resize))
        return scenarios

    def available_erase_install_scenarios(
        self, install_min: int
    ) -> list[tuple[int, GuidedStorageTargetEraseInstall]]:
        scenarios: list[tuple[int, GuidedStorageTargetEraseInstall]] = []
        if self.model.storage_version < 2:
            return []

        for disk in self.potential_boot_disks(check_boot=False):
            # Skip RAID until we know how to proceed.
            if not isinstance(disk, ModelDisk):
                continue

            if disk.ptable == "unsupported":
                # Let's not mess up with unsupported ptables. We can't remove
                # partitions on these.
                continue

            for partition in disk.partitions():
                if partition._is_in_use:
                    continue

                if partition.os is None:
                    continue

                # Make an ephemeral copy of the disk object with the relevant
                # partition removed. Then it's as if we're installing in the
                # resulting gap (which will include free space that was
                # directly before or after the partition that we removed).
                altered_disk = disk._excluding_partition(partition)
                if not boot.can_be_boot_device(altered_disk, with_reformatting=False):
                    continue

                gap = gaps.find_gap_after_removal(
                    altered_disk, removed_partition=partition
                )
                if not self.use_gap_has_enough_room_for_partitions(altered_disk, gap):
                    log.error(
                        "skipping TargetEraseInstall: not enough room for primary"
                        " partitions after removing %s from %s",
                        partition.number,
                        disk.id,
                    )
                    continue

                capability_info = CapabilityInfo()
                for variation in self.find_variations(core_boot_classic=False):
                    capability_info.combine(
                        variation.capability_info_for_gap(gap, install_min)
                    )

                erase = GuidedStorageTargetEraseInstall(
                    disk.id,
                    partition.number,
                    allowed=capability_info.allowed,
                    disallowed=capability_info.disallowed,
                )
                scenarios.append((gap.size, erase))
        return scenarios

    async def v2_guided_GET(self, wait: bool = False) -> GuidedStorageResponseV2:
        """Acquire a list of possible guided storage configuration scenarios.
        Results are sorted by the size of the space potentially available to
        the install."""
        probe_resp = await self._probe_response(wait, GuidedStorageResponseV2)
        if probe_resp is not None:
            return probe_resp

        # TODO We should probably use temporary copies of the storage model and
        # try to apply each scenario that we want to return. If an error is
        # encountered when applying a scenario, we should skip it and log why.
        # This should avoid problems such as "Exceeded number of available
        # partitions" that we struggle to manually anticipate.
        scenarios = []
        install_min = self.calculate_suggested_install_min()

        classic_capabilities = self.get_classic_capabilities()

        if GuidedCapability.DIRECT in classic_capabilities:
            scenarios.append((0, GuidedStorageTargetManual()))

        scenarios.extend(self.available_target_reformat_scenarios(install_min))
        scenarios.extend(self.available_use_gap_scenarios(install_min))
        scenarios.extend(self.available_target_resize_scenarios(install_min))
        scenarios.extend(self.available_erase_install_scenarios(install_min))

        scenarios.sort(reverse=True, key=lambda x: x[0])
        return GuidedStorageResponseV2(
            status=ProbeStatus.DONE,
            configured=self.model.guided_configuration,
            targets=[s[1] for s in scenarios],
        )

    async def v2_guided_POST(self, data: GuidedChoiceV2) -> GuidedStorageResponseV2:
        log.debug(data)
        self.locked_probe_data = True
        await self.guided(data)
        if not data.capability.supports_manual_customization():
            # Going forward, we probably want the client to call POST
            # /storage/v2 when they are done ; rather than conditionally
            # marking the model configured here. This requires a way to tell
            # the client whether manual customization is possible though.
            await self.configured()
        return await self.v2_guided_GET()

    async def v2_reformat_disk_POST(self, data: ReformatDisk) -> StorageResponseV2:
        self.locked_probe_data = True
        self.reformat(self.model._one(id=data.disk_id), data.ptable)
        return await self.v2_GET()

    async def v2_add_boot_partition_POST(self, disk_id: str) -> StorageResponseV2:
        log.debug("v2_add_boot_partition: disk-id: %s", disk_id)
        self.locked_probe_data = True
        disk = self.model._one(id=disk_id)
        if disk.ptable == "unsupported":
            raise StorageInvalidUsageError(
                "cannot modify a disk with an unsupported partition table"
            )
        if boot.is_boot_device(disk):
            raise StorageConstraintViolationError(
                "device already has bootloader partition"
            )
        if DeviceAction.TOGGLE_BOOT not in DeviceAction.supported(disk):
            raise StorageConstraintViolationError("disk does not support boot partiton")
        self.add_boot_disk(disk)
        return await self.v2_GET()

    async def v2_add_partition_POST(self, data: AddPartitionV2) -> StorageResponseV2:
        log.debug(data)
        self.locked_probe_data = True
        if data.partition.boot is not None:
            raise StorageInvalidUsageError(
                "add_partition does not support changing boot"
            )
        disk = self.model._one(id=data.disk_id)
        if disk.ptable == "unsupported":
            raise StorageInvalidUsageError(
                "cannot modify a disk with an unsupported partition table"
            )
        requested_size = data.partition.size or 0
        if requested_size > data.gap.size:
            raise StorageConstraintViolationError("new partition too large")
        if requested_size < 1:
            requested_size = data.gap.size
        # empty string is an unformatted partition
        fstype = data.partition.format or None
        spec: FileSystemSpec = {}

        if fstype is not None:
            spec["fstype"] = fstype
        if data.partition.mount is not None:
            spec["mount"] = data.partition.mount
        if data.partition.name is not None:
            raise StorageInvalidUsageError(
                "setting the partition name is not implemented"
            )
        check_esp_fstype(data.partition.mount, fstype)

        gap = gaps.at_offset(disk, data.gap.offset).split(requested_size)[0]
        self.create_partition(disk, gap, spec, wipe="superblock")
        return await self.v2_GET()

    async def v2_delete_partition_POST(
        self, data: ModifyPartitionV2
    ) -> StorageResponseV2:
        log.debug(data)
        self.locked_probe_data = True
        disk = self.model._one(id=data.disk_id)
        if disk.ptable == "unsupported":
            raise StorageInvalidUsageError(
                "cannot modify a disk with an unsupported partition table"
            )
        partition = self.get_partition(disk, data.partition.number)
        self.delete_partition(partition)
        return await self.v2_GET()

    async def v2_edit_partition_POST(
        self, data: ModifyPartitionV2
    ) -> StorageResponseV2:
        log.debug(data)
        self.locked_probe_data = True
        disk = self.model._one(id=data.disk_id)
        if disk.ptable == "unsupported":
            raise StorageInvalidUsageError(
                "cannot modify a disk with an unsupported partition table"
            )
        partition = self.get_partition(disk, data.partition.number)
        if (
            data.partition.size not in (None, partition.size)
            and self.app.opts.storage_version < 2
        ):
            raise StorageInvalidUsageError(
                "edit_partition does not support changing size"
            )
        if data.partition.boot is not None and data.partition.boot != partition.boot:
            raise StorageInvalidUsageError(
                "edit_partition does not support changing boot"
            )
        if data.partition.name != partition.partition_name:
            if data.partition.name is None:
                # FIXME Instead of checking if data.partition.name is None,
                # what we really want to know is whether the name field is
                # present in the request. Unfortunately, None is the default
                # value so there is no easy way to make the distinction between
                # these two scenarios:
                # 1. No intention to change the partition name:
                #     {"partition": {"number": 1, ...}
                # 2. Attempting to reset the partition name:
                #     {"partition": {"number": 1, "name": null, ...}
                log.warning(
                    "cannot tell if the user wants to keep the current"
                    " partition name or reset it ; assuming they want to keep it"
                )
            else:
                raise StorageInvalidUsageError(
                    "edit_partition does not support changing partition name"
                )
        spec: PartitionSpec = {}

        # Handle mounts
        if data.partition.mount is None:
            # Preserve the existing mount.
            spec["mount"] = partition.mount
        elif data.partition.mount == "":
            # Make this partition unmounted
            spec["mount"] = None
        else:
            spec["mount"] = data.partition.mount

        # Handle filesystem format
        if data.partition.format is not None:
            if data.partition.format != partition.original_fstype():
                if data.partition.wipe is None and partition.preserve:
                    raise StorageInvalidUsageError(
                        "changing format of an existing partition requires a wipe value"
                    )
            if data.partition.format == "":
                # Making this partition unformatted
                spec["fstype"] = None
            else:
                spec["fstype"] = data.partition.format

        # An omitted or empty fstype restores the original filesystem.
        fstype = spec.get("fstype") or partition.original_fstype()
        check_esp_fstype(spec["mount"], fstype)

        if data.partition.size is not None:
            spec["size"] = data.partition.size
        spec["wipe"] = data.partition.wipe
        self.partition_disk_handler(disk, spec, partition=partition)
        return await self.v2_GET()

    async def v2_volume_group_DELETE(self, id: str) -> StorageResponseV2:
        """Delete the VG specified by its ID. Any associated LV will be deleted
        as well."""
        self.locked_probe_data = True

        if (vg := self.model._one(type="lvm_volgroup", id=id)) is None:
            raise StorageNotFoundError(f"could not find existing VG '{id}'")
        assert isinstance(vg, LVM_VolGroup)

        self.delete_volgroup(vg)
        return await self.v2_GET()

    async def v2_logical_volume_DELETE(self, id: str) -> StorageResponseV2:
        """Delete the LV specified by its ID."""
        self.locked_probe_data = True

        if (lv := self.model._one(type="lvm_partition", id=id)) is None:
            raise StorageNotFoundError(f"could not find existing LV '{id}'")
        assert isinstance(lv, LVM_LogicalVolume)

        self.delete_logical_volume(lv)
        return await self.v2_GET()

    async def v2_raid_DELETE(self, id: str) -> StorageResponseV2:
        """Delete the Raid specified by its ID. Any associated partition will
        be deleted as well."""
        self.locked_probe_data = True

        if (raid := self.model._one(type="raid", id=id)) is None:
            raise StorageNotFoundError(f"could not find existing RAID '{id}'")
        assert isinstance(raid, Raid)

        self.delete_raid(raid)
        return await self.v2_GET()

    @exclusive
    async def do_entropy_check(
        self,
        request: snapdtypes.SystemActionRequest,
        variation_info: VariationInfo,
    ) -> snapdtypes.EntropyCheckResponse:
        async with AsyncExitStack() as es:
            if variation_info.needs_systems_mount:
                mounter = SystemsDirMounter(self.app, variation_info.name)
                await es.enter_async_context(mounter.mounted())

            return await self.app.snapdapi.v2.systems[variation_info.label].POST(
                request,
                raise_for_status=False,
                return_type=snapdtypes.EntropyCheckResponse,
            )

    async def v2_calculate_entropy_POST(
        self, data: CalculateEntropyRequest
    ) -> EntropyResponse:
        validate_pin_pass(
            passphrase_allowed=True,
            pin_allowed=True,
            passphrase=data.passphrase,
            pin=data.pin,
        )

        if data.passphrase is None and data.pin is None:
            raise StorageInvalidUsageError("must supply one of pin and passphrase")

        # checking entropy requires an encrypted core boot system to refer to
        info = self._info
        if info is None:
            caps = {
                GuidedCapability.CORE_BOOT_ENCRYPTED,
                GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED,
                GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED,
            }
            for candidate_info in self._variation_info.values():
                if caps & set(candidate_info.capability_info.allowed):
                    info = candidate_info
                    break

        if info is None:
            raise StorageInvalidUsageError("no suitable system found")

        if data.pin is not None:
            request = snapdtypes.SystemActionRequest(
                action=snapdtypes.SystemAction.CHECK_PIN, pin=data.pin
            )
        else:
            request = snapdtypes.SystemActionRequest(
                action=snapdtypes.SystemAction.CHECK_PASSPHRASE,
                passphrase=data.passphrase,
            )

        result = await self.do_entropy_check(request, info)

        # TODO check the response-code instead.
        if result.entropy_bits is not None:
            # Let's consider this a "good" response
            return EntropyResponse(
                success=True,
                entropy_bits=result.entropy_bits,
                min_entropy_bits=result.min_entropy_bits,
                optimal_entropy_bits=result.optimal_entropy_bits,
            )

        if result.kind == snapdtypes.EntropyCheckResponseKind.UNSUPPORTED:
            # TODO determine why we're running into UNSUPPORTED sometimes.
            log.warning(
                'v2/systems/%s action="%s" returned "%s"',
                info.label,
                request.action,
                result.kind,
            )
            raise RuntimeError('entropy check failed: snapd returned "unsupported"')

        assert result.value is not None

        # This is a bad response
        return EntropyResponse(
            success=False,
            entropy_bits=result.value.entropy_bits,
            min_entropy_bits=result.value.min_entropy_bits,
            optimal_entropy_bits=result.value.optimal_entropy_bits,
            failure_reasons=[reason.value for reason in result.value.reasons],
        )

    async def v2_core_boot_recovery_key_GET(self) -> str:
        if not self._configured:
            raise StorageInvalidUsageError("storage model is not yet configured")
        if (self.model.guided_configuration is None) or (
            self.model.guided_configuration.capability
            != GuidedCapability.CORE_BOOT_ENCRYPTED
        ):
            raise StorageInvalidUsageError("not using core boot encrypted")

        if self.model.core_boot_recovery_key is None:
            # The recovery key only becomes available just before we get to the
            # finish-install step, which is very late.
            raise StorageInvalidUsageError("recovery key is not yet available")

        key = self.model.core_boot_recovery_key._key

        assert key is not None  # To help the static type checker

        return key

    async def v2_core_boot_encryption_features_GET(
        self,
    ) -> List[CoreBootEncryptionFeature]:
        """Return a list of encryption features (i.e., pin, passphrase)
        supported when installing with TPM/FDE. If multiple variations support
        TPM/FDE, only the first one is accounted for. Although it sounds like
        an arbitrary choice, it is consistent with the implementation of
        set_info_for_capability, which is used when doing a POST to
        /storage/v2/guided (the user does not choose which variation to use)."""
        # Typically, this endpoint is used by the desktop installer before any
        # POST /storage/* is done. This means we can't "guess" what the user
        # wants to do, not even if they really want to do TPM/FDE.
        for variation in self._variation_info.values():
            try:
                features: list[snapdtypes.EncryptionFeature] = (
                    variation.system.storage_encryption.features
                )
            except AttributeError:
                continue

            if features is None:
                # Snapd is not offering pin/passphrase.
                return []

            return [CoreBootEncryptionFeature(feature.value) for feature in features]

        raise StorageInvalidUsageError("no suitable variation for core boot")

    async def v2_core_boot_encryption_requirements_GET(
        self,
    ) -> List[CoreBootEncryptionRequirement]:
        """Return a list of requirements that must be met for storage
        encryption to be supported when installing with TPM/FDE. If multiple
        variations support TPM/FDE, only the first one is accounted for.
        Although it sounds like an arbitrary choice, it is consistent with the
        implementation of set_info_for_capability, which is used when doing a
        POST to /storage/v2/guided (the user does not choose which variation
        to use)."""
        # Typically, this endpoint is used by the desktop installer before any
        # POST /storage/* is done. This means we can't "guess" what the user
        # wants to do, not even if they really want to do TPM/FDE.
        for variation in self._variation_info.values():
            try:
                requirements: list[snapdtypes.EncryptionRequirement] = (
                    variation.system.storage_encryption.requirements
                )
            except AttributeError:
                continue

            if requirements is None:
                # Snapd is not reporting any requirement.
                return []

            return [
                CoreBootEncryptionRequirement(requirement.value)
                for requirement in requirements
            ]

        raise StorageInvalidUsageError("no suitable variation for core boot")

    async def execute_fix_action(
        self, action: CoreBootFixActionWithArgs, system_label: str | None
    ) -> None:
        async def shutdown_action(action):
            if self.app.opts.dry_run:
                self.app.exit()
                return

            casper.disable_media_eject_prompt()
            await action()

        @attr.s(auto_attribs=True)
        class LocalAction:
            coroutine_function: Callable[..., Coroutine[Any, Any, None]]
            args: list[Any]

        # Actions that are handled by Subiquity, not snapd.
        local_actions = {
            CoreBootFixAction.REBOOT: LocalAction(
                shutdown_action, [shutdown.initiate_reboot]
            ),
            CoreBootFixAction.REBOOT_TO_FW_SETTINGS: LocalAction(
                shutdown_action, [shutdown.initiate_reboot_to_fw_settings]
            ),
            CoreBootFixAction.SHUTDOWN: LocalAction(
                shutdown_action, [shutdown.initiate_poweroff]
            ),
        }

        if action.type in local_actions:
            action = local_actions[action.type]
            await action.coroutine_function(*action.args)
            return

        # Note that although we could, we currently do not look for
        # self._info.label here if the system label is not specified. This is
        # because in the normal flow, fix-encryption-support is called *before*
        # choosing a variation.
        label_filter = system_label if system_label is not None else False
        try:
            variation = next(
                self.find_variations(core_boot_classic=True, label=label_filter)
            )
        except StopIteration:
            raise RuntimeError("could not find relevant core boot classic variation")

        system = await self.app.snapdapi.v2.systems[variation.label].POST(
            snapdtypes.SystemActionRequest(
                action=snapdtypes.SystemAction.FIX_ENCRYPTION_SUPPORT,
                fix_action=action.type,
                args=action.args,
            ),
            return_type=snapdtypes.SystemDetails,
        )

        # Ideally, we should update the existing variation rather than recreating it.
        # This will save us a call to snapd and the logic will be cleaner.
        try:
            has_beta_entropy_check = await self.app.snapdinfo.has_beta_entropy_check()
        except ValueError as exc:
            log.debug(
                "cannot check if snapd has beta entropy check, assuming yes: %s", exc
            )
            has_beta_entropy_check = True

        info = self.info_for_system(
            variation.name,
            variation.label,
            system,
            has_beta_entropy_check=has_beta_entropy_check,
        )
        self._maybe_disable_encryption(info)
        self._variation_info[variation.name] = info

    async def v2_core_boot_fix_encryption_support_POST(
        self, data: CoreBootFixEncryptionSupport
    ) -> None:
        await self.execute_fix_action(data.action, data.system_label)

    async def dry_run_wait_probe_POST(self) -> None:
        if not self.app.opts.dry_run:
            raise NotImplementedError

        # This will start the probe task if not yet started.
        self.ensure_probing()

        await self._probe_task.task

    @with_context(name="probe_once", description="restricted={restricted}")
    async def _probe_once(self, *, context, restricted):
        if restricted:
            probe_types = {"blockdev", "filesystem", "nvme"}
            fname = "probe-data-restricted.json"
            key = "ProbeDataRestricted"
        else:
            probe_types = {"defaults", "filesystem_sizing"}
            if self.app.opts.use_os_prober:
                probe_types |= {"os"}
            fname = "probe-data.json"
            key = "ProbeData"
        storage = await self.app.prober.get_storage(probe_types)
        # It is possible for the user to submit filesystem config
        # while a probert probe is running. We don't want to overwrite
        # the users config with a blank one if this happens! (See
        # https://bugs.launchpad.net/bugs/1954848).
        # Without any probe data yet, there is no config to overwrite and the
        # data is still needed (https://bugs.launchpad.net/bugs/2169146).
        if self._configured and self.model._probe_data is not None:
            return
        fpath = os.path.join(self.app.block_log_dir, fname)
        with open(fpath, "w") as fp:
            json.dump(storage, fp, indent=4)
        self.app.note_file_for_apport(key, fpath)
        if not self.locked_probe_data:
            self.queued_probe_data = None
            self.model.load_probe_data(storage)
        else:
            self.queued_probe_data = storage

    @with_context()
    async def _probe(self, *, context=None):
        self._errors = {}
        for restricted, kind, short_label in [
            (False, ErrorReportKind.BLOCK_PROBE_FAIL, "block"),
            (True, ErrorReportKind.DISK_PROBE_FAIL, "disk"),
        ]:
            if self.app.opts.block_probing_timeout is None:
                probert_timeout = None
            else:
                probert_timeout = self.app.opts.block_probing_timeout
                if self.app.opts.use_os_prober:
                    # We know that os-prober is going to be (very) slow on some
                    # systems, let's give probert more time.
                    probert_timeout *= 2
            try:
                start = time.time()
                await self._probe_once_task.start(
                    context=context, restricted=restricted
                )
                # We wait on the task directly here, not
                # self._probe_once_task.wait as if _probe_once_task
                # gets cancelled, we should be cancelled too.
                await asyncio.wait_for(self._probe_once_task.task, probert_timeout)
            except Exception as exc:
                block_discover_log.exception(
                    "block probing failed restricted=%s", restricted
                )
                report = self.app.make_apport_report(kind, "block probing")
                if report is not None:
                    self._errors[restricted] = (exc, report)
                continue
            finally:
                elapsed = time.time() - start
                log.debug(f"{short_label} probing took {elapsed:.1f} seconds")
                # In the past, this start_monitor() equivalent was much sooner.
                # We don't actually need the information it provides though
                # until a probe has finished, so the start_monitor() is delayed
                # to here. start_monitor() is allowed after a failed probe, in
                # case of a hotplug event, perhaps to remove a problematic
                # device.
                self.start_monitor()
            break

    def firmware_supports_nvmeotcp_boot(self, fw: dict[str, str]) -> bool:
        """Tell whether the system supports NVMe/TCP booting. This is solely
        determined by checking for:
         * the presence of a NBFT ; or
         * the presence of a known-good firmware model/version."""
        edk2_timberland_sig = {
            "bios-vendor": "EFI Development Kit II / OVMF",
            "bios-version": "0.0.0",
            "bios-release-date": "02/06/2015",
        }
        if pathlib.Path("/sys/firmware/acpi/tables/NBFT").exists():
            log.debug("firmware seems to support booting with NVMe/TCP (NBFT found)")
            return True
        elif set(edk2_timberland_sig.items()).issubset(set(fw.items())):
            log.debug(
                "firmware seems to support booting with NVMe/TCP"
                " (EDK II from Timberland SIG found)"
            )
            return True
        else:
            log.debug("firmware does not seem to support booting with NVMe/TCP")
            return False

    async def _probe_firmware(self) -> None:
        fw = await self.app.prober.get_firmware()

        log.debug("detected firmware information: %s", fw)

        assume_supported = self.firmware_supports_nvmeotcp_boot(fw)

        if self.model.opt_supports_nvme_tcp_booting not in (None, assume_supported):
            log.debug("but CLI argument states otherwise, so ignoring")

        self.model.detected_supports_nvme_tcp_booting = assume_supported

    def get_bootable_matching_disks(
        self, match: MatchDirective | Sequence[MatchDirective]
    ) -> list[_Device]:
        """given a match directive, find disks or disk-like devices for which
        we have a plan to boot, and return them.
        As match directives are autoinstall-supplied, raise AutoinstallError if
        no matching disk is found."""
        disks = self.potential_boot_disks(with_reformatting=True)
        matching_disks = self.model.disks_for_match(disks, match)
        if not matching_disks:
            raise AutoinstallError(f"Failed to find matching device for {match}")
        return matching_disks

    def get_bootable_matching_disk(
        self, match: MatchDirective | Sequence[MatchDirective]
    ) -> _Device:
        """given a match directive, find disks or disk-like devices for which
        we have a plan to boot, and return the best matching one of those.
        As match directives are autoinstall-supplied, raise AutoinstallError if
        no matching disk is found."""
        matching_disks = self.get_bootable_matching_disks(match)
        assert matching_disks
        return matching_disks[0]

    def has_valid_non_core_boot_variation(self) -> bool:
        try:
            next(self.find_variations(valid=True, core_boot_classic=False))
        except StopIteration:
            return False
        return True

    async def ensure_core_boot_autoinstall_capability_compatible(
        self, capability, *, accepted_errors: set[CoreBootAvailabilityErrorKind] = set()
    ) -> None:
        for allowed in self.find_allowed_capabilities(core_boot_classic=True):
            if capability.is_compatible_with(allowed):
                return

        if capability == GuidedCapability.CORE_BOOT_ENCRYPTED:
            encryption_text = _("with encryption")
        elif capability == GuidedCapability.CORE_BOOT_UNENCRYPTED:
            encryption_text = _("without encryption")
        else:
            raise RuntimeError(f"invalid capability {capability.name}")

        # Now let's generate an autoinstall error that includes usable info
        error = None
        try:
            variation, disallowed_errors = self._find_disallowed_errors(capability)
        except ValueError:
            pass
        else:
            try:
                # We pick the first one ...
                error = next(iter(disallowed_errors or []))
            except StopIteration:
                pass
            else:
                # Let's check if the user accepts this error
                actions = {action.type for action in error.actions}
                if (
                    error.kind in accepted_errors
                    and CoreBootFixAction.PROCEED in actions
                ):
                    # We do, let's proceed and retry
                    action_proceed = CoreBootFixActionWithArgs(
                        type=CoreBootFixAction.PROCEED,
                        args=CoreBootFixActionArgs(
                            error_kinds=[error.kind],
                        ),
                    )
                    await self.execute_fix_action(
                        action_proceed, system_label=variation.label
                    )
                    await self.ensure_core_boot_autoinstall_capability_compatible(
                        capability, accepted_errors=accepted_errors
                    )
                    return
                raise AutoinstallError(
                    _(
                        f"hybrid layout ({encryption_text}) is not available: {error.kind.value}"
                    )
                )
        raise AutoinstallError(f"hybrid layout ({encryption_text}) is not available")

    async def get_core_boot_autoinstall_capability(
        self, *, encrypted: bool | None
    ) -> GuidedCapability:
        core_boot_caps = set(self.find_allowed_capabilities(core_boot_classic=True))
        GC = GuidedCapability
        if encrypted is None:
            # NOTE: We try to decide here if we want to do encryption or not.
            # But another approach would be to set:
            #   capability = GC.CORE_BOOT_PREFER_ENCRYPTED
            # and have the decision done in self.guided. This would require
            # some code change such as making
            # GuidedCapability.is_compatible_with() commutative though.
            if (
                GC.CORE_BOOT_ENCRYPTED in core_boot_caps
                or GC.CORE_BOOT_PREFER_ENCRYPTED in core_boot_caps
            ):
                capability = GC.CORE_BOOT_ENCRYPTED
            else:
                capability = GC.CORE_BOOT_UNENCRYPTED
        elif encrypted:
            capability = GC.CORE_BOOT_ENCRYPTED
        else:
            capability = GC.CORE_BOOT_UNENCRYPTED

        # this check is conceptually unnecessary but results in a
        # much cleaner error message...

        await self.ensure_core_boot_autoinstall_capability_compatible(
            capability,
            accepted_errors=self.accepted_errors,
        )
        return capability

    async def run_autoinstall_guided(self, layout):
        name = layout["name"]
        password = None
        sizing_policy = None
        guided_recovery_key: Union[bool, RecoveryKey] = False

        if name == "hybrid":
            if "accepted-errors" in layout:
                accepted_errors = layout["accepted-errors"]
                if isinstance(accepted_errors, str):
                    accepted_errors = [accepted_errors]
                kinds = set()
                for kind in accepted_errors:
                    try:
                        kinds.add(CoreBootAvailabilityErrorKind(kind))
                    except ValueError:
                        raise AutoinstallError(
                            f"invalid error kind {kind!r} in 'accepted-errors'"
                        ) from None
                self.accepted_errors = kinds

            capability = await self.get_core_boot_autoinstall_capability(
                encrypted=layout.get("encrypted", None)
            )
            # Default to reformat_disk for backward compatibility:
            # mode was previously forbidden for hybrid, so all existing
            # autoinstall configs implicitly relied on reformat_disk.
            mode = layout.get("mode", "reformat_disk")
            try:
                self.validate_layout_mode(mode)
            except ValueError as e:
                raise AutoinstallError(str(e)) from None
            if mode == "use_gap" and not self.opts.experimental_use_gap_tpm_fde:
                raise AutoinstallError(
                    "use_gap mode with hybrid (TPM/FDE) layout requires "
                    "the --experimental-use-gap-tpm-fde flag"
                )
        else:
            # this check is conceptually unnecessary but results in a
            # much cleaner error message...
            if not self.has_valid_non_core_boot_variation():
                raise Exception(
                    "must use name: hybrid when installing core boot classic"
                )
            mode = layout.get("mode", "reformat_disk")
            self.validate_layout_mode(mode)
            password = layout.get("password", None)
            recovery_key = layout.get("recovery-key", False)
            if name == "lvm":
                sizing_policy = SizingPolicy.from_string(
                    layout.get("sizing-policy", None)
                )

            if name in AUTOINSTALL_LAYOUT_CAPABILITIES:
                unencrypted, encrypted = AUTOINSTALL_LAYOUT_CAPABILITIES[name]
                capability = encrypted if password is not None else unencrypted
            elif name == "dd":
                capability = GuidedCapability.DD
                assert mode == "reformat_disk"
            else:
                capability = GuidedCapability.DIRECT

            if recovery_key and password is None:
                raise Exception(
                    "recovery_key can only be used if password is specified"
                )

            if capability.is_lvm() or capability.is_btrfs():
                guided_recovery_key = RecoveryKey.from_autoinstall(recovery_key)

        if mode == "reformat_disk":
            match = layout.get("match", {"size": "largest"})
            ptable = layout.get("ptable")
            disk = self.get_bootable_matching_disk(match)
            target = GuidedStorageTargetReformat(
                disk_id=disk.id, ptable=ptable, allowed=[]
            )
        elif mode == "use_gap":
            match = layout.get("match", {})
            bootable_disks = self.get_bootable_matching_disks(match)
            gap = gaps.largest_gap(bootable_disks)
            if not gap:
                raise Exception(
                    "autoinstall cannot configure storage "
                    "- no gap found large enough for install"
                )
            target = GuidedStorageTargetUseGap(
                disk_id=gap.device.id, gap=gap, allowed=[]
            )

        reset_partition = False
        reset_partition_size = None
        rp_input = layout.get("reset-partition", None)
        if rp_input:
            reset_partition = True
            # bool is a subclass of int -- check for int explicitly
            if isinstance(rp_input, str) or type(rp_input) is int:
                reset_partition_size = int(human2bytes(rp_input))
                log.info(
                    "autoinstall: will install reset partition "
                    f"of size {reset_partition_size}"
                )
            else:
                log.info("autoinstall: will install reset partition")

        log.info(
            f"autoinstall: running guided {capability} install in "
            f"mode {mode} using {target}"
        )
        try:
            await self.guided(
                GuidedChoiceV2(
                    target=target,
                    capability=capability,
                    password=password,
                    recovery_key=guided_recovery_key,
                    sizing_policy=sizing_policy,
                    reset_partition=reset_partition,
                    reset_partition_size=reset_partition_size,
                ),
                reset_partition_only=layout.get("reset-partition-only", False),
            )
        except IncompatibleLocationError as e:
            raise AutoinstallError(_("cannot install at this location")) from e

    def validate_layout_mode(self, mode):
        if mode not in ("reformat_disk", "use_gap"):
            raise ValueError(f"Unknown layout mode {mode}")

    @with_context()
    async def convert_autoinstall_config(self, context=None):
        assert self.ai_data is not None
        # Log disabled to prevent LUKS password leak
        # log.debug("self.ai_data = %s", self.ai_data)
        if "layout" in self.ai_data:
            if "config" in self.ai_data:
                log.warning(
                    "The 'storage' section should not contain both "
                    "'layout' and 'config', using 'layout'"
                )
            await self.run_autoinstall_guided(self.ai_data["layout"])
        elif "config" in self.ai_data:
            if self.app.base_model.source.current.type.startswith("dd-"):
                raise Exception("must not use config: when installing a disk image")
            # XXX in principle should there be a way to influence the
            # variation chosen here? Not with current use cases for
            # variations anyway.
            for variation in self.find_variations(valid=True, core_boot_classic=False):
                self._info = variation
                break
            else:
                raise Exception(
                    "must not use config: when installing core boot classic"
                )
            self.model.apply_autoinstall_config(self.ai_data["config"])
        self.model.swap = self.ai_data.get("swap")
        self.model.grub = self.ai_data.get("grub")

    def start(self):
        if self.model.firmware_type == FirmwareType.PREP:
            self.supports_resilient_boot = False
        else:
            version_number = read_ubuntu_info(
                dry_run=self.app.opts.dry_run
            ).version_number()
            self.supports_resilient_boot = version_number >= (20, 4)
        self._start_task = schedule_task(self._start())

    async def _start(self):
        await self._probe_task.start()
        await self._probe_firmware_task.start()

    def start_monitor(self):
        if self._configured:
            return

        log.debug("start_monitor")
        if self._pyudev_context is None:
            self._pyudev_context = pyudev.Context()
        self._monitor = pyudev.Monitor.from_netlink(self._pyudev_context)
        self._monitor.filter_by(subsystem="block")
        self._monitor.start()
        loop = asyncio.get_running_loop()
        loop.add_reader(self._monitor.fileno(), self._udev_event)

    def stop_monitor(self):
        if self._monitor is None:
            return

        log.debug("stop_monitor")
        loop = asyncio.get_running_loop()
        loop.remove_reader(self._monitor.fileno())

        self._monitor = None

    def ensure_probing(self):
        try:
            self._probe_task.start_sync()
        except TaskAlreadyRunningError:
            log.debug("Skipping run of Probert - probe run already active")
        else:
            log.debug("Triggered Probert run on udev event")

    def _udev_event(self):
        # We outright stop monitoring because we're not super concerned about
        # the specifics of the udev event, only that one happened and that when
        # the events settle, we want to reprobe.  This is significantly faster
        # than keeping a monitor around and draining the event queue.
        # LP: #2009141
        self.stop_monitor()

        cp = run_command(["udevadm", "settle", "-t", "0"])

        if cp.returncode != 0:
            log.debug("waiting 0.1 to let udev event queue settle")
            loop = asyncio.get_running_loop()
            loop.call_later(0.1, self._udev_event)
            return
        self.ensure_probing()

    def make_autoinstall(self):
        if self.model.dd_target is None:
            rendered = self.model.render()
            r = {"config": rendered["storage"]["config"]}
            if "swap" in rendered:
                r["swap"] = rendered["swap"]
        else:
            r = {
                "layout": {
                    "name": "dd",
                    "match": {
                        "path": self.model.dd_target.path,
                    },
                },
            }
        return r

    async def _pre_shutdown(self):
        """This function is executed just before rebooting and after copying
        logs to the target. This means bugs reports are unlikely to include
        execution logs from this function and therefore diagnosing issues is a
        challenge. Let's try to keep it as simple as possible.

        Another approach to execute commands before reboot is to place scripts in
        /usr/lib/systemd/system-shutdown and lean on systemd-shutdown(8) to
        execute them after unmounting most file-systems.

        See this PR for an example (the PR was eventually reverted because it
        didn't address the issue we tried to solve at the time).
        https://github.com/canonical/subiquity/pull/2064
        """
        if not self.reset_partition_only:
            # /target is mounted only if the installation was actually started.
            try:
                await self.app.command_runner.run(["mountpoint", "/target"])
            except subprocess.CalledProcessError:
                log.debug(
                    "/target does not exist or is not mounted,"
                    " skipping call to umount --recursive"
                )
            else:
                await self.app.command_runner.run(["umount", "--recursive", "/target"])
        # Make sure we only execute the zpool export command if it is
        # available. By default, zfsutils-linux is not installed in the live
        # installer environment. It gets dynamically installed by curtin when
        # needed.
        if shutil.which("zpool") is not None:
            await self.app.command_runner.run(["zpool", "export", "-a"])
