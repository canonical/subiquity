# Copyright 2022 Canonical, Ltd.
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
import contextlib
import copy
import itertools
import re
import subprocess
import uuid
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase, mock

import attrs
import jsonschema
import requests
import requests_mock
from curtin.commands.extract import TrivialSourceHandler
from jsonschema.validators import validator_for

from subiquity.common.os import UbuntuInfo
from subiquity.common.storage import boot, gaps, labels
from subiquity.common.storage.actions import DeviceAction
from subiquity.common.storage.requirements import GuidanceMessageKind, Requirements
from subiquity.common.types.storage import (
    AddPartitionV2,
    CalculateEntropyRequest,
    CoreBootAvailabilityErrorKind,
    CoreBootEncryptionFeature,
    CoreBootEncryptionRequirement,
    CoreBootEncryptionSupportError,
    CoreBootFixAction,
    CoreBootFixActionArgs,
    CoreBootFixActionWithArgs,
    CoreBootFixActionWithCategoryAndArgs,
    CoreBootFixEncryptionSupport,
    EntropyResponse,
    FirmwareType,
    Gap,
    GapUsable,
    GuidedCapability,
    GuidedChoiceV2,
    GuidedDisallowedCapability,
    GuidedDisallowedCapabilityReason,
    GuidedStorageTargetEraseInstall,
    GuidedStorageTargetManual,
    GuidedStorageTargetReformat,
    GuidedStorageTargetResize,
    GuidedStorageTargetUseGap,
    ModifyPartitionV2,
    Partition,
    ProbeStatus,
    ReformatDisk,
    SizingPolicy,
    StorageRequirementStatus,
)
from subiquity.models.source import CatalogEntryVariation
from subiquity.models.storage import dehumanize_size
from subiquity.models.tests.test_storage import (
    FakeStorageInfo,
    make_disk,
    make_filesystem,
    make_model,
    make_model_and_disk,
    make_model_and_lv,
    make_model_and_raid,
    make_model_and_vg,
    make_mount,
    make_nvme_controller,
    make_partition,
    make_raid,
)
from subiquity.server.autoinstall import AutoinstallError
from subiquity.server.controllers.storage import (
    DRY_RUN_RESET_SIZE,
    CapabilityInfo,
    StorageConstraintViolationError,
    StorageController,
    StorageInvalidUsageError,
    StorageNotFoundError,
    VariationInfo,
    validate_pin_pass,
)
from subiquity.server.dryrun import DRConfig
from subiquity.server.snapd import api as snapdapi
from subiquity.server.snapd import types as snapdtypes
from subiquity.server.snapd.core_boot_installer import CoreBootInstaller
from subiquity.server.snapd.info import SnapdInfo
from subiquity.server.snapd.system_getter import SystemGetter
from subiquity.server.snapd.types import VolumesAuth, VolumesAuthMode
from subiquity.server.types import InstallerChannels
from subiquitycore.snapd import AsyncSnapd, SnapdConnection, get_fake_connection
from subiquitycore.tests.mocks import make_app
from subiquitycore.tests.parameterized import parameterized
from subiquitycore.tests.util import random_string
from subiquitycore.utils import matching_dicts

firmware_types = [(fwt,) for fwt in list(FirmwareType)]
firmware_types_and_ptables = [
    (fwt, pt) for fwt in list(FirmwareType) for pt in ("gpt", "msdos", "vtoc")
]


default_capabilities = [
    GuidedCapability.DIRECT,
    GuidedCapability.LVM,
    GuidedCapability.LVM_LUKS,
    GuidedCapability.ZFS,
    GuidedCapability.ZFS_LUKS_KEYSTORE,
    GuidedCapability.BTRFS,
    GuidedCapability.BTRFS_LUKS,
]

# GPT type UUID for a Linux filesystem data partition (curtin flag "linux").
GPT_LINUX_TYPE = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"


default_capabilities_disallowed_too_small = [
    GuidedDisallowedCapability(
        capability=cap, reason=GuidedDisallowedCapabilityReason.TOO_SMALL
    )
    for cap in default_capabilities
]


class TestValidatePinPass(TestCase):
    def test_valid_pin(self):
        validate_pin_pass(
            passphrase_allowed=False, pin_allowed=True, passphrase=None, pin="1234"
        )

    def test_invalid_pin(self):
        with self.assertRaisesRegex(
            StorageInvalidUsageError, "pin is a string of digits"
        ):
            validate_pin_pass(
                passphrase_allowed=False, pin_allowed=True, passphrase=None, pin="abcd"
            )

    def test_valid_passphrase(self):
        validate_pin_pass(
            passphrase_allowed=True, pin_allowed=False, passphrase="abcd", pin=None
        )

    def test_unexpected_passphrase(self):
        with self.assertRaisesRegex(
            StorageInvalidUsageError, "unexpected passphrase supplied"
        ):
            validate_pin_pass(
                passphrase_allowed=False, pin_allowed=False, passphrase="abcd", pin=None
            )

    def test_unexpected_pin(self):
        with self.assertRaisesRegex(
            StorageInvalidUsageError, "unexpected pin supplied"
        ):
            validate_pin_pass(
                passphrase_allowed=False, pin_allowed=False, passphrase=None, pin="1234"
            )

    def test_pin_and_pass_supplied(self):
        with self.assertRaisesRegex(
            StorageInvalidUsageError,
            "must supply at most one of pin and passphrase",
        ):
            validate_pin_pass(
                passphrase_allowed=True, pin_allowed=True, passphrase="abcd", pin="1234"
            )


class TestSubiquityControllerStorage(IsolatedAsyncioTestCase):
    MOCK_PREFIX = "subiquity.server.controllers.storage."

    def setUp(self):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = "UEFI"
        self.app.command_runner = mock.AsyncMock()
        self.app.prober = mock.AsyncMock()
        self.app.prober.get_storage = mock.AsyncMock()
        self.app.block_log_dir = "/inexistent"
        self.app.note_file_for_apport = mock.Mock()
        self.app.snapdinfo = mock.Mock(spec=SnapdInfo)
        self.ctrler = StorageController(app=self.app)
        self.ctrler._configured = True

    def test_find_variations__no_filter(self):
        self.ctrler._variation_info = {
            "one": VariationInfo(
                name="one",
                label="enhanced-secureboot-desktop",
                system=mock.Mock(),
            ),
            "two": VariationInfo(
                name="two",
                label=None,
                system=None,
            ),
        }
        v1, v2 = self.ctrler.find_variations()

        self.assertEqual("one", v1.name)
        self.assertEqual("two", v2.name)

        # This is the same with explicit values.
        v1, v2 = self.ctrler.find_variations(
            valid=None, core_boot_classic=None, label=False
        )

        self.assertEqual("one", v1.name)
        self.assertEqual("two", v2.name)

    def test_find_variations__label_filter(self):
        self.ctrler._variation_info = {
            "one": VariationInfo(
                name="one",
                label="enhanced-secureboot-desktop",
                system=mock.Mock(),
            ),
            "two": VariationInfo(
                name="two",
                label=None,
            ),
        }
        [v1] = self.ctrler.find_variations(label="enhanced-secureboot-desktop")
        [v2] = self.ctrler.find_variations(label=None)

        self.assertEqual("one", v1.name)
        self.assertEqual("two", v2.name)

    def test_find_variations__core_boot_classic_filter(self):
        self.ctrler._variation_info = {
            "one": VariationInfo(
                name="one",
                label="enhanced-secureboot-desktop",
                system=mock.Mock(),
            ),
            "two": VariationInfo(
                name="two",
                label=None,
            ),
        }
        [v1] = self.ctrler.find_variations(core_boot_classic=True)
        [v2] = self.ctrler.find_variations(core_boot_classic=False)

        self.assertEqual("one", v1.name)
        self.assertEqual("two", v2.name)

    def test_find_variations__valid_filter(self):
        self.ctrler._variation_info = {
            "one": VariationInfo(
                name="one",
                label="enhanced-secureboot-desktop",
                system=mock.Mock(),
            ),
            "two": VariationInfo.classic(name="two", min_size=mock.Mock()),
        }
        [v1] = self.ctrler.find_variations(valid=False)
        [v2] = self.ctrler.find_variations(valid=True)

        self.assertEqual("one", v1.name)
        self.assertEqual("two", v2.name)

    def test_find_variations__no_match(self):
        self.ctrler._variation_info = {
            "one": VariationInfo.dd(name="one", min_size=mock.Mock()),
            "two": VariationInfo.classic(name="two", min_size=mock.Mock()),
        }
        variations = self.ctrler.find_variations(core_boot_classic=True)

        self.assertEqual([], list(variations))

    def test_find_allowed_capabilities(self):
        v1 = VariationInfo.dd(name="one", min_size=mock.Mock())
        v2 = VariationInfo.classic(name="two", min_size=mock.Mock())

        v1.capability_info.disallow_all(GuidedDisallowedCapabilityReason.TOO_SMALL)

        expected = {
            GuidedCapability.DIRECT,
            GuidedCapability.LVM,
            GuidedCapability.LVM_LUKS,
            GuidedCapability.ZFS,
            GuidedCapability.ZFS_LUKS_KEYSTORE,
            GuidedCapability.BTRFS,
            GuidedCapability.BTRFS_LUKS,
        }

        with mock.patch.object(
            self.ctrler, "find_variations", return_value=iter([v1, v2])
        ) as m_find_variations:
            self.assertEqual(expected, set(self.ctrler.find_allowed_capabilities()))

        m_find_variations.assert_called_once_with(valid=True, core_boot_classic=None)

    def test_find_allowed_capabilities__core_boot(self):
        v = VariationInfo(
            name="two",
            label="enhanced-secureboot-desktop",
            min_size=mock.Mock(),
            capability_info=CapabilityInfo(
                allowed=[GuidedCapability.CORE_BOOT_ENCRYPTED]
            ),
        )

        with mock.patch.object(
            self.ctrler, "find_variations", return_value=iter([v])
        ) as m_find_variations:
            self.assertEqual(
                {GuidedCapability.CORE_BOOT_ENCRYPTED},
                set(self.ctrler.find_allowed_capabilities(core_boot_classic=True)),
            )

        m_find_variations.assert_called_once_with(valid=True, core_boot_classic=True)

    def test_find_disallowed_errors(self):
        v = VariationInfo.dd(name="one", min_size=mock.Mock())

        v.capability_info.disallow_all(GuidedDisallowedCapabilityReason.TOO_SMALL)

        with mock.patch.object(self.ctrler, "find_variations", return_value=iter([v])):
            var, errors = self.ctrler._find_disallowed_errors(GuidedCapability.DD)

        self.assertEqual(v, var)
        self.assertIsNone(errors)

    def test_find_disallowed_errors__core_boot(self):
        v = VariationInfo(
            name="one",
            min_size=mock.Mock(),
            label="enhanced-secureboot-desktop",
            capability_info=CapabilityInfo(
                allowed=[GuidedCapability.CORE_BOOT_ENCRYPTED]
            ),
        )

        core_boot_errors = [mock.Mock(), mock.Mock()]

        v.capability_info.disallow_all(
            GuidedDisallowedCapabilityReason.TOO_SMALL, errors=core_boot_errors
        )

        with mock.patch.object(self.ctrler, "find_variations", return_value=iter([v])):
            var, errors = self.ctrler._find_disallowed_errors(
                GuidedCapability.CORE_BOOT_ENCRYPTED
            )

        self.assertEqual(v, var)
        self.assertIs(core_boot_errors, errors)

    def test_find_disallowed_errors__core_boot_compatible(self):
        v = VariationInfo(
            name="one",
            min_size=mock.Mock(),
            label="enhanced-secureboot-desktop",
            capability_info=CapabilityInfo(
                allowed=[GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED]
            ),
        )

        core_boot_errors = [mock.Mock(), mock.Mock()]

        v.capability_info.disallow_all(
            GuidedDisallowedCapabilityReason.TOO_SMALL, errors=core_boot_errors
        )

        with mock.patch.object(self.ctrler, "find_variations", return_value=iter([v])):
            var, errors = self.ctrler._find_disallowed_errors(
                GuidedCapability.CORE_BOOT_ENCRYPTED
            )

        self.assertEqual(v, var)
        self.assertIs(core_boot_errors, errors)

    def test_find_disallowed_errors__allowed(self):
        v = VariationInfo.dd(name="one", min_size=mock.Mock())

        with mock.patch.object(self.ctrler, "find_variations", return_value=iter([v])):
            with self.assertRaises(ValueError):
                self.ctrler._find_disallowed_errors(GuidedCapability.DD)

    def test_find_disallowed_errors__not_found(self):
        v1 = VariationInfo.dd(name="one", min_size=mock.Mock())
        v2 = VariationInfo.classic(name="two", min_size=mock.Mock())

        with mock.patch.object(
            self.ctrler, "find_variations", return_value=iter([v1, v2])
        ):
            with self.assertRaises(ValueError):
                self.ctrler._find_disallowed_errors(
                    GuidedCapability.CORE_BOOT_ENCRYPTED
                )

    @parameterized.expand(
        (
            (snapdtypes.PresenceValue.OPTIONAL,),
            (snapdtypes.PresenceValue.REQUIRED,),
        )
    )
    def test_maybe_disable_encryption_with_nvidia_component(self, presence):
        kernel_name = "nvidia-kernel"
        component_name = "nvidia-595-uda-ko"
        available_optional = snapdtypes.AvailableOptional()
        if presence == snapdtypes.PresenceValue.OPTIONAL:
            available_optional.components[kernel_name] = [component_name]
        system = snapdtypes.SystemDetails(
            label="enhanced-secureboot-desktop",
            model=snapdtypes.Model(
                architecture="arm64",
                snaps=[
                    snapdtypes.ModelSnap(
                        default_channel="26.04/beta",
                        id="kernel-id",
                        name=kernel_name,
                        type=snapdtypes.ModelSnapType.KERNEL,
                        components={
                            component_name: snapdtypes.Presence(presence=presence)
                        },
                    )
                ],
            ),
            available_optional=available_optional,
        )
        info = VariationInfo(
            name="minimal-enhanced-secureboot",
            label=system.label,
            system=system,
            capability_info=CapabilityInfo(
                allowed=[GuidedCapability.CORE_BOOT_UNENCRYPTED]
            ),
        )
        self.ctrler.model = make_model(FirmwareType.UEFI)
        self.app.base_model.source.search_drivers = True

        if presence == snapdtypes.PresenceValue.OPTIONAL:
            self.assertEqual([component_name], info.available_kernel_components)
            self.assertEqual([], info.required_kernel_components)
        else:
            self.assertEqual([], info.available_kernel_components)
            self.assertEqual([component_name], info.required_kernel_components)

        self.ctrler._maybe_disable_encryption(info)

        self.assertEqual(
            [GuidedCapability.CORE_BOOT_UNENCRYPTED], info.capability_info.allowed
        )
        self.assertEqual([], info.capability_info.disallowed)

    def test_maybe_disable_encryption_without_nvidia_components(self):
        system = snapdtypes.SystemDetails(
            label="enhanced-secureboot-desktop",
            model=snapdtypes.Model(
                architecture="arm64",
                snaps=[
                    snapdtypes.ModelSnap(
                        default_channel="26.04/beta",
                        id="kernel-id",
                        name="kernel",
                        type=snapdtypes.ModelSnapType.KERNEL,
                    )
                ],
            ),
            available_optional=snapdtypes.AvailableOptional(),
        )
        info = VariationInfo(
            name="minimal-enhanced-secureboot",
            label=system.label,
            system=system,
            capability_info=CapabilityInfo(
                allowed=[GuidedCapability.CORE_BOOT_UNENCRYPTED]
            ),
        )
        self.ctrler.model = make_model(FirmwareType.UEFI)
        self.app.base_model.source.search_drivers = True

        self.assertEqual([], info.available_kernel_components)
        self.assertEqual([], info.required_kernel_components)

        self.ctrler._maybe_disable_encryption(info)

        self.assertEqual([], info.capability_info.allowed)
        [disallowed] = info.capability_info.disallowed
        self.assertEqual(GuidedCapability.CORE_BOOT_UNENCRYPTED, disallowed.capability)
        self.assertEqual(
            GuidedDisallowedCapabilityReason.THIRD_PARTY_DRIVERS, disallowed.reason
        )

    # ------------------------------------------------------------------
    # VariationInfo.is_core_boot_use_gap_compatible
    # ------------------------------------------------------------------
    # For a "gpt" volume, offsets_and_sizes() starts at the gpt
    # min_start_offset (GPT_OVERHEAD // 2 == 1 MiB). With two non-MBR
    # structures mimicking a real gadget (a 100 MiB system-boot and a
    # 1 GiB system-data), the resulting spans are
    # [1 MiB, 101 MiB] and [101 MiB, 1125 MiB], so the gap must cover
    # [1 MiB, 1125 MiB] (1124 MiB) for the check to pass.
    def _make_info_for_gap_compat(self, schema="gpt", structures=None) -> VariationInfo:
        if structures is None:
            structures = [
                snapdtypes.VolumeStructure(size=100 << 20),
                snapdtypes.VolumeStructure(size=1024 << 20),
            ]
        volume = snapdtypes.Volume(
            schema=schema, structure=structures, bootloader="grub"
        )
        system = snapdtypes.SystemDetails(
            label="enhanced-secureboot-desktop",
            model=snapdtypes.Model(architecture="amd64", snaps=[]),
            volumes={"pc": volume},
        )
        return VariationInfo(
            name="test",
            label="enhanced-secureboot-desktop",
            system=system,
        )

    def test_is_core_boot_use_gap_compatible__not_disk(self):
        info = self._make_info_for_gap_compat()
        gap = gaps.Gap(device=mock.Mock(), offset=0, size=1200 << 20)
        self.assertFalse(info.is_core_boot_use_gap_compatible(gap))

    def test_is_core_boot_use_gap_compatible__ptable_mismatch(self):
        info = self._make_info_for_gap_compat(schema="gpt")
        disk = make_disk(make_model(), ptable="msdos")
        gap = gaps.Gap(device=disk, offset=0, size=1200 << 20)
        self.assertFalse(info.is_core_boot_use_gap_compatible(gap))

    def test_is_core_boot_use_gap_compatible__exact_fit(self):
        info = self._make_info_for_gap_compat()
        disk = make_disk(make_model(), ptable="gpt")
        gap = gaps.Gap(device=disk, offset=1 << 20, size=1124 << 20)
        self.assertTrue(info.is_core_boot_use_gap_compatible(gap))

    def test_is_core_boot_use_gap_compatible__larger_gap(self):
        info = self._make_info_for_gap_compat()
        disk = make_disk(make_model(), ptable="gpt")
        gap = gaps.Gap(device=disk, offset=0, size=1200 << 20)
        self.assertTrue(info.is_core_boot_use_gap_compatible(gap))

    def test_is_core_boot_use_gap_compatible__gap_starts_late(self):
        info = self._make_info_for_gap_compat()
        disk = make_disk(make_model(), ptable="gpt")
        gap = gaps.Gap(device=disk, offset=50 << 20, size=1124 << 20)
        self.assertFalse(info.is_core_boot_use_gap_compatible(gap))

    def test_is_core_boot_use_gap_compatible__gap_ends_early(self):
        info = self._make_info_for_gap_compat()
        disk = make_disk(make_model(), ptable="gpt")
        gap = gaps.Gap(device=disk, offset=1 << 20, size=50 << 20)
        self.assertFalse(info.is_core_boot_use_gap_compatible(gap))

    def test_is_core_boot_use_gap_compatible__mbr_skipped(self):
        # An MBR-role structure is ignored by offsets_and_sizes(), so
        # placing it outside the gap must not affect compatibility.
        structures = [
            snapdtypes.VolumeStructure(size=1 << 20, role=snapdtypes.Role.MBR),
            snapdtypes.VolumeStructure(size=100 << 20),
            snapdtypes.VolumeStructure(size=1024 << 20),
        ]
        info = self._make_info_for_gap_compat(structures=structures)
        disk = make_disk(make_model(), ptable="gpt")
        gap = gaps.Gap(device=disk, offset=1 << 20, size=1124 << 20)
        self.assertTrue(info.is_core_boot_use_gap_compatible(gap))

    def test_is_core_boot_use_gap_compatible__explicit_offset_outside_gap(self):
        structures = [
            snapdtypes.VolumeStructure(size=100 << 20),
            snapdtypes.VolumeStructure(offset=2000 << 20, size=1024 << 20),
        ]
        info = self._make_info_for_gap_compat(structures=structures)
        disk = make_disk(make_model(), ptable="gpt")
        gap = gaps.Gap(device=disk, offset=1 << 20, size=1124 << 20)
        self.assertFalse(info.is_core_boot_use_gap_compatible(gap))

    @parameterized.expand(
        (
            (
                True,
                {GuidedCapability.CORE_BOOT_ENCRYPTED},
                GuidedCapability.CORE_BOOT_ENCRYPTED,
            ),
            (
                True,
                {GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED},
                GuidedCapability.CORE_BOOT_ENCRYPTED,
            ),
            (
                True,
                {GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED},
                GuidedCapability.CORE_BOOT_ENCRYPTED,
            ),
            (True, {GuidedCapability.CORE_BOOT_UNENCRYPTED}, AutoinstallError),
            (True, set(), AutoinstallError),
            (
                False,
                {GuidedCapability.CORE_BOOT_UNENCRYPTED},
                GuidedCapability.CORE_BOOT_UNENCRYPTED,
            ),
            (
                False,
                {GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED},
                GuidedCapability.CORE_BOOT_UNENCRYPTED,
            ),
            (
                False,
                {GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED},
                GuidedCapability.CORE_BOOT_UNENCRYPTED,
            ),
            (False, {GuidedCapability.CORE_BOOT_ENCRYPTED}, AutoinstallError),
            (False, set(), AutoinstallError),
            (
                None,
                {GuidedCapability.CORE_BOOT_ENCRYPTED},
                GuidedCapability.CORE_BOOT_ENCRYPTED,
            ),
            (
                None,
                {GuidedCapability.CORE_BOOT_UNENCRYPTED},
                GuidedCapability.CORE_BOOT_UNENCRYPTED,
            ),
            (
                None,
                {GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED},
                GuidedCapability.CORE_BOOT_ENCRYPTED,
            ),
            (
                None,
                {GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED},
                GuidedCapability.CORE_BOOT_UNENCRYPTED,
            ),
            (
                None,
                {
                    GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED,
                    GuidedCapability.CORE_BOOT_ENCRYPTED,
                },
                GuidedCapability.CORE_BOOT_ENCRYPTED,
            ),
            (None, set(), AutoinstallError),
        )
    )
    async def test_get_core_boot_autoinstall_capability(
        self, encrypted: bool, allowed_caps: set[GuidedCapability], expected
    ):
        with mock.patch.object(
            self.ctrler,
            "find_allowed_capabilities",
            side_effect=lambda **_: iter(allowed_caps),
        ):
            if expected is AutoinstallError:
                ctx = self.assertRaises(expected)
            else:
                ctx = contextlib.nullcontext()
            with ctx:
                self.assertEqual(
                    expected,
                    await self.ctrler.get_core_boot_autoinstall_capability(
                        encrypted=encrypted
                    ),
                )

    @staticmethod
    def _make_core_boot_error(
        kind=CoreBootAvailabilityErrorKind.RUNNING_IN_VM,
        action_types=(CoreBootFixAction.PROCEED,),
    ):
        return CoreBootEncryptionSupportError(
            kind=kind,
            message="msg",
            actions=[
                CoreBootFixActionWithCategoryAndArgs(type=t, for_user=False, args=None)
                for t in action_types
            ],
        )

    @parameterized.expand(
        (
            # No accepted-errors
            (CoreBootAvailabilityErrorKind.RUNNING_IN_VM, True, set(), False),
            # We should proceed past the accepted error
            (
                CoreBootAvailabilityErrorKind.RUNNING_IN_VM,
                True,
                {CoreBootAvailabilityErrorKind.RUNNING_IN_VM},
                True,
            ),
            # In the unlikely event that running-in-vm would not offer an Action.PROCEED
            (
                CoreBootAvailabilityErrorKind.RUNNING_IN_VM,
                False,
                {CoreBootAvailabilityErrorKind.RUNNING_IN_VM},
                False,
            ),
            # No error found
            (
                None,
                True,
                {CoreBootAvailabilityErrorKind.RUNNING_IN_VM},
                False,
            ),
        )
    )
    async def test_ensure_core_boot_autoinstall_capability_compatible(
        self,
        error_kind: CoreBootAvailabilityErrorKind | None,
        has_proceed_action: bool,
        accepted_errors: set[CoreBootAvailabilityErrorKind],
        expect_success: bool,
    ):
        errors = []
        if error_kind is not None:
            action_types = [] if not has_proceed_action else [CoreBootFixAction.PROCEED]
            errors.append(
                self._make_core_boot_error(kind=error_kind, action_types=action_types)
            )
            not_avail_regex = f"not available: {re.escape(error_kind.value)}$"
        else:
            not_avail_regex = "not available$"
        # First call to find_allowed_capabilities: no compatible cap, reach the
        # disallowed-error path. Recursive second call (if any): a compatible
        # cap is found, terminate the recursion.
        p_find_allowed = mock.patch.object(
            self.ctrler,
            "find_allowed_capabilities",
            side_effect=[
                iter([]),
                iter([GuidedCapability.CORE_BOOT_ENCRYPTED]),
            ],
        )
        p_find_disallowed = mock.patch.object(
            self.ctrler,
            "_find_disallowed_errors",
            return_value=(VariationInfo(name="foo", label="my-label"), errors),
        )
        p_fix_action = mock.patch.object(self.ctrler, "execute_fix_action")

        with p_find_allowed, p_find_disallowed, p_fix_action as m_fix_action:
            coro = self.ctrler.ensure_core_boot_autoinstall_capability_compatible(
                GuidedCapability.CORE_BOOT_ENCRYPTED,
                accepted_errors=accepted_errors,
            )

            if expect_success:
                await coro
                m_fix_action.assert_awaited_once_with(
                    CoreBootFixActionWithArgs(
                        type=CoreBootFixAction.PROCEED,
                        args=CoreBootFixActionArgs(error_kinds=[error_kind]),
                    ),
                    system_label="my-label",
                )
            else:
                with self.assertRaisesRegex(AutoinstallError, not_avail_regex):
                    await coro
                m_fix_action.assert_not_awaited()

    async def test_ensure_core_boot_autoinstall_capability_compatible_errors_none(
        self,
    ):
        p_find_allowed = mock.patch.object(
            self.ctrler, "find_allowed_capabilities", return_value=iter([])
        )
        p_find_disallowed = mock.patch.object(
            self.ctrler,
            "_find_disallowed_errors",
            return_value=(VariationInfo(name="foo", label="my-label"), None),
        )

        with p_find_allowed, p_find_disallowed:
            with self.assertRaisesRegex(AutoinstallError, "not available$"):
                await self.ctrler.ensure_core_boot_autoinstall_capability_compatible(
                    GuidedCapability.CORE_BOOT_UNENCRYPTED
                )

    async def test_probe_restricted(self):
        await self.ctrler._probe_once(context=None, restricted=True)
        expected = {"blockdev", "filesystem", "nvme"}
        self.app.prober.get_storage.assert_called_with(expected)

    async def test_probe_os_prober_false(self):
        self.app.opts.use_os_prober = False
        await self.ctrler._probe_once(context=None, restricted=False)
        actual = self.app.prober.get_storage.call_args.args[0]
        self.assertTrue({"defaults"} <= actual)
        self.assertNotIn("os", actual)

    async def test_probe_os_prober_true(self):
        self.app.opts.use_os_prober = True
        await self.ctrler._probe_once(context=None, restricted=False)
        actual = self.app.prober.get_storage.call_args.args[0]
        self.assertTrue({"defaults", "os"} <= actual)

    async def test_probe_once_ctrler_configured(self):
        self.ctrler._configured = True
        self.ctrler.queued_probe_data = None
        with mock.patch.object(self.ctrler.model, "load_probe_data") as load:
            await self.ctrler._probe_once(restricted=True)
        self.assertIsNone(self.ctrler.queued_probe_data)
        load.assert_not_called()

    @mock.patch("subiquity.server.controllers.storage.open", mock.mock_open())
    async def test_probe_once_ctrler_configured_without_probe_data(self):
        # LP: #2169146 - storage can be marked configured before the first
        # probe finishes, e.g. when the client restarts after a refresh.
        self.ctrler._configured = True
        self.ctrler.model = make_model()
        self.ctrler.model._probe_data = None
        self.app.prober.get_storage = mock.AsyncMock(return_value={})
        with mock.patch.object(self.ctrler.model, "load_probe_data") as load:
            await self.ctrler._probe_once(restricted=True)
        load.assert_called_once_with({})

    fw_lenovo = {
        "bios-vendor": "LENOVO",
        "bios-version": "R10ET39W (1.24 )",
        "bios-release-date": "08/12/2019",
    }
    fw_edk2_timberland = {
        "bios-vendor": "EFI Development Kit II / OVMF",
        "bios-version": "0.0.0",
        "bios-release-date": "02/06/2015",
    }

    @parameterized.expand(
        (
            (False, fw_lenovo, False),
            (False, fw_edk2_timberland, True),
            (True, fw_lenovo, True),
            (True, fw_edk2_timberland, True),
        )
    )
    async def test_firmware_supports_nvmeotcp_boot(
        self, nbft_exists: bool, firmware: dict[str, str], expected: bool
    ):
        with mock.patch("pathlib.Path.exists", return_value=nbft_exists):
            self.assertEqual(
                expected, self.ctrler.firmware_supports_nvmeotcp_boot(firmware)
            )

    @parameterized.expand(
        (
            (False, True, True),
            (False, False, False),
            (False, None, False),
            (True, True, False),
            (True, False, True),
            (True, None, False),
        )
    )
    async def test__probe_firmware(
        self,
        fw_supports: bool,
        opt_supports: bool | None,
        expect_log: bool,
    ):
        self.ctrler.model.opt_supports_nvme_tcp_booting = opt_supports
        with mock.patch.object(self.app.prober, "get_firmware", return_value=None):
            with mock.patch.object(
                self.ctrler, "firmware_supports_nvmeotcp_boot", return_value=fw_supports
            ):
                with self.assertLogs(
                    "subiquity.server.controllers.storage", level="DEBUG"
                ) as debug:
                    await self.ctrler._probe_firmware()
        self.assertEqual(
            fw_supports, self.ctrler.model.detected_supports_nvme_tcp_booting
        )
        found_log = "but CLI argument states otherwise, so ignoring" in [
            record.msg for record in debug.records
        ]
        self.assertEqual(expect_log, found_log)

    async def test_layout_no_grub_or_swap(self):
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        self.ctrler.run_autoinstall_guided = mock.AsyncMock()

        self.ctrler.ai_data = {
            "layout": {"name": "direct"},
        }

        await self.ctrler.convert_autoinstall_config()
        curtin_cfg = model.render()
        self.assertNotIn("grub", curtin_cfg)
        self.assertNotIn("swap", curtin_cfg)

    @parameterized.expand(((True,), (False,)))
    async def test_layout_plus_grub(self, reorder_uefi):
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        self.ctrler.run_autoinstall_guided = mock.AsyncMock()

        self.ctrler.ai_data = {
            "layout": {"name": "direct"},
            "grub": {"reorder_uefi": reorder_uefi},
        }

        await self.ctrler.convert_autoinstall_config()
        curtin_cfg = model.render()
        self.assertEqual(reorder_uefi, curtin_cfg["grub"]["reorder_uefi"])

    @mock.patch("subiquity.server.controllers.storage.open", mock.mock_open())
    async def test_probe_once_locked_probe_data(self):
        self.ctrler._configured = False
        self.ctrler.locked_probe_data = True
        self.ctrler.queued_probe_data = None
        self.app.prober.get_storage = mock.AsyncMock(return_value={})
        with mock.patch.object(self.ctrler.model, "load_probe_data") as load:
            await self.ctrler._probe_once(restricted=True)
        self.assertEqual(self.ctrler.queued_probe_data, {})
        load.assert_not_called()

    @parameterized.expand(((0,), ("1G",)))
    async def test_layout_plus_swap(self, swapsize):
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        self.ctrler.run_autoinstall_guided = mock.AsyncMock()

        self.ctrler.ai_data = {"layout": {"name": "direct"}, "swap": {"size": swapsize}}

        await self.ctrler.convert_autoinstall_config()
        curtin_cfg = model.render()
        self.assertEqual(swapsize, curtin_cfg["swap"]["size"])

    async def test_apply_autoinstall_config_rejects_non_ext4_boot(self):
        model, disk = make_model_and_disk(FirmwareType.UEFI)

        part = make_partition(model, disk)
        fs = make_filesystem(model, part, fstype="xfs")
        make_mount(model, fs, "/")

        self.ctrler.model = model
        self.ctrler.reset_partition_only = False
        self.ctrler.ai_data = {"layout": {"name": "direct"}}
        self.ctrler._start_task = asyncio.Future()
        self.ctrler._start_task.set_result(None)
        self.ctrler._probe_task = mock.Mock(wait=mock.AsyncMock())
        self.ctrler._probe_firmware_task = mock.Mock(wait=mock.AsyncMock())
        self.ctrler._examine_systems_task = mock.Mock(wait=mock.AsyncMock())
        self.ctrler._errors = {}

        with mock.patch.object(self.ctrler, "convert_autoinstall_config"):
            with mock.patch.object(
                model, "needs_bootloader_partition", return_value=False
            ):
                with mock.patch(
                    "subiquity.common.storage.requirements.read_ubuntu_info",
                    return_value=UbuntuInfo(
                        release="26.10",
                        codename="stonking",
                        pretty_name="Ubuntu Stonking Stingray (development branch)",
                    ),
                ):
                    with self.assertRaisesRegex(AutoinstallError, "ext4 filesystem"):
                        await self.ctrler.apply_autoinstall_config()

    @mock.patch("subiquity.server.controllers.storage.open", mock.mock_open())
    async def test_probe_once_unlocked_probe_data(self):
        self.ctrler._configured = False
        self.ctrler.locked_probe_data = False
        self.ctrler.queued_probe_data = None
        self.app.prober.get_storage = mock.AsyncMock(return_value={})
        with mock.patch.object(self.ctrler.model, "load_probe_data") as load:
            await self.ctrler._probe_once(restricted=True)
        self.assertIsNone(self.ctrler.queued_probe_data, {})
        load.assert_called_once_with({})

    async def test_v2_reset_POST_no_queued_data(self):
        self.ctrler.queued_probe_data = None
        with mock.patch.object(self.ctrler.model, "load_probe_data") as load:
            await self.ctrler.v2_reset_POST()
        load.assert_not_called()

    async def test_v2_reset_POST_queued_data(self):
        self.ctrler.queued_probe_data = {}
        with mock.patch.object(self.ctrler.model, "load_probe_data") as load:
            await self.ctrler.v2_reset_POST()
        load.assert_called_once_with({})

    async def test_v2_ensure_transaction_POST(self):
        self.ctrler.locked_probe_data = False
        await self.ctrler.v2_ensure_transaction_POST()
        self.assertTrue(self.ctrler.locked_probe_data)

    async def test_v2_reformat_disk_POST(self):
        self.ctrler.locked_probe_data = False
        with mock.patch.object(self.ctrler, "reformat") as reformat:
            await self.ctrler.v2_reformat_disk_POST(ReformatDisk(disk_id="dev-sda"))
        self.assertTrue(self.ctrler.locked_probe_data)
        reformat.assert_called_once()

    @mock.patch(MOCK_PREFIX + "boot.is_boot_device", mock.Mock(return_value=True))
    async def test_v2_add_boot_partition_POST_existing_bootloader(self):
        self.ctrler.locked_probe_data = False
        with mock.patch.object(self.ctrler, "add_boot_disk") as add_boot_disk:
            with self.assertRaisesRegex(
                StorageConstraintViolationError, "device already has bootloader"
            ):
                await self.ctrler.v2_add_boot_partition_POST("dev-sda")
        self.assertTrue(self.ctrler.locked_probe_data)
        add_boot_disk.assert_not_called()

    @mock.patch(MOCK_PREFIX + "boot.is_boot_device", mock.Mock(return_value=False))
    @mock.patch(MOCK_PREFIX + "DeviceAction.supported", mock.Mock(return_value=[]))
    async def test_v2_add_boot_partition_POST_not_supported(self):
        self.ctrler.locked_probe_data = False
        with mock.patch.object(self.ctrler, "add_boot_disk") as add_boot_disk:
            with self.assertRaisesRegex(
                StorageConstraintViolationError, "disk does not support boot"
            ):
                await self.ctrler.v2_add_boot_partition_POST("dev-sda")
        self.assertTrue(self.ctrler.locked_probe_data)
        add_boot_disk.assert_not_called()

    async def test_v2_add_boot_partition_POST_unsupported_ptable(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk(ptable="unsupported")

        with mock.patch.object(self.ctrler, "add_boot_disk") as add_boot_disk:
            with self.assertRaisesRegex(
                StorageInvalidUsageError, "unsupported partition table"
            ):
                await self.ctrler.v2_add_boot_partition_POST(d.id)
        self.assertTrue(self.ctrler.locked_probe_data)
        add_boot_disk.assert_not_called()

    @mock.patch(MOCK_PREFIX + "boot.is_boot_device", mock.Mock(return_value=False))
    @mock.patch(
        MOCK_PREFIX + "DeviceAction.supported",
        mock.Mock(return_value=[DeviceAction.TOGGLE_BOOT]),
    )
    async def test_v2_add_boot_partition_POST(self):
        self.ctrler.locked_probe_data = False
        with mock.patch.object(self.ctrler, "add_boot_disk") as add_boot_disk:
            await self.ctrler.v2_add_boot_partition_POST("dev-sda")
        self.assertTrue(self.ctrler.locked_probe_data)
        add_boot_disk.assert_called_once()

    async def test_v2_add_partition_POST_changing_boot(self):
        self.ctrler.locked_probe_data = False
        data = AddPartitionV2(
            disk_id="dev-sda",
            partition=Partition(
                format="ext4",
                mount="/",
                boot=True,
            ),
            gap=Gap(
                offset=1 << 20,
                size=1000 << 20,
                usable=GapUsable.YES,
            ),
        )
        with mock.patch.object(self.ctrler, "create_partition") as create_part:
            with self.assertRaisesRegex(
                StorageInvalidUsageError, "does not support changing boot"
            ):
                await self.ctrler.v2_add_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        create_part.assert_not_called()

    async def test_v2_add_partition_POST_too_large(self):
        self.ctrler.locked_probe_data = False
        data = AddPartitionV2(
            disk_id="dev-sda",
            partition=Partition(
                format="ext4",
                mount="/",
                size=2000 << 20,
            ),
            gap=Gap(
                offset=1 << 20,
                size=1000 << 20,
                usable=GapUsable.YES,
            ),
        )
        with mock.patch.object(self.ctrler, "create_partition") as create_part:
            with self.assertRaisesRegex(StorageConstraintViolationError, "too large"):
                await self.ctrler.v2_add_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        create_part.assert_not_called()

    async def test_v2_add_partition_POST_change_pname(self):
        self.ctrler.locked_probe_data = False
        data = AddPartitionV2(
            disk_id="dev-sda",
            partition=Partition(
                format="ext4",
                mount="/",
                name="Foobar",
            ),
            gap=Gap(
                offset=1 << 20,
                size=1000 << 20,
                usable=GapUsable.YES,
            ),
        )
        with mock.patch.object(self.ctrler, "create_partition") as create_part:
            with self.assertRaisesRegex(
                StorageInvalidUsageError, "partition name is not implemented"
            ):
                await self.ctrler.v2_add_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        create_part.assert_not_called()

    async def test_v2_add_partition_POST_unsupported_ptable(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk(ptable="unsupported")
        data = AddPartitionV2(
            disk_id=d.id,
            partition=Partition(
                format="ext4",
                mount="/",
                size=2000 << 20,
            ),
            gap=Gap(
                offset=1 << 20,
                size=1000 << 20,
                usable=GapUsable.YES,
            ),
        )
        with mock.patch.object(self.ctrler, "create_partition") as create_part:
            with self.assertRaisesRegex(
                StorageInvalidUsageError, "unsupported partition table"
            ):
                await self.ctrler.v2_add_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        create_part.assert_not_called()

    @mock.patch(MOCK_PREFIX + "gaps.at_offset")
    async def test_v2_add_partition_POST(self, at_offset):
        at_offset.split = mock.Mock(return_value=[mock.Mock()])
        self.ctrler.locked_probe_data = False
        data = AddPartitionV2(
            disk_id="dev-sda",
            partition=Partition(
                format="ext4",
                mount="/",
            ),
            gap=Gap(
                offset=1 << 20,
                size=1000 << 20,
                usable=GapUsable.YES,
            ),
        )
        with mock.patch.object(self.ctrler, "create_partition") as create_part:
            await self.ctrler.v2_add_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        create_part.assert_called_once()

    @mock.patch(MOCK_PREFIX + "gaps.at_offset")
    async def test_v2_add_partition_POST_esp_must_be_fat(self, at_offset):
        gap = Gap(offset=1 << 20, size=1000 << 20, usable=GapUsable.YES)
        for fstype, allowed in (("ext4", False), ("", False), ("fat32", True)):
            data = AddPartitionV2(
                disk_id="dev-sda",
                partition=Partition(format=fstype, mount="/boot/efi"),
                gap=gap,
            )
            with self.subTest(fstype=fstype):
                with mock.patch.object(self.ctrler, "create_partition") as create:
                    if allowed:
                        await self.ctrler.v2_add_partition_POST(data)
                        create.assert_called_once()
                    else:
                        with self.assertRaisesRegex(
                            StorageInvalidUsageError, "must be formatted as FAT"
                        ):
                            await self.ctrler.v2_add_partition_POST(data)
                        create.assert_not_called()

    async def test_v2_delete_partition_POST_unsupported_ptable(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk(ptable="unsupported")
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1),
        )
        with mock.patch.object(self.ctrler, "delete_partition") as del_part:
            with mock.patch.object(self.ctrler, "get_partition"):
                with self.assertRaisesRegex(
                    StorageInvalidUsageError, "unsupported partition table"
                ):
                    await self.ctrler.v2_delete_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        del_part.assert_not_called()

    async def test_v2_delete_partition_POST(self):
        self.ctrler.locked_probe_data = False
        data = ModifyPartitionV2(
            disk_id="dev-sda",
            partition=Partition(number=1),
        )
        with mock.patch.object(self.ctrler, "delete_partition") as del_part:
            with mock.patch.object(self.ctrler, "get_partition"):
                await self.ctrler.v2_delete_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        del_part.assert_called_once()

    async def test_v2_edit_partition_POST_change_boot(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, boot=True),
        )
        existing = make_partition(self.ctrler.model, d, size=1000 << 20)
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                with self.assertRaisesRegex(StorageInvalidUsageError, "changing boot"):
                    await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_not_called()

    @parameterized.expand(((None, False), ("ext4", False), ("fat32", True)))
    async def test_v2_edit_partition_POST_esp_must_be_fat(self, fmt, allowed):
        """An existing non-FAT partition can't become the ESP unless reformatted
        as FAT (LP: #2141786)."""
        self.ctrler.model, d = make_model_and_disk()
        existing = make_partition(self.ctrler.model, d, size=1000 << 20, preserve=True)
        existing.number = 1
        fs = make_filesystem(self.ctrler.model, existing, fstype="ext4")
        self.ctrler.model._orig_config = self.ctrler.model._render_actions()
        fs.preserve = True
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(
                number=1,
                mount="/boot/efi",
                format=fmt,
                wipe="superblock",
            ),
        )
        with (
            mock.patch.object(self.ctrler, "partition_disk_handler") as handler,
            mock.patch.object(self.ctrler, "get_partition", return_value=existing),
        ):
            if allowed:
                await self.ctrler.v2_edit_partition_POST(data)
                handler.assert_called_once()
            else:
                with self.assertRaisesRegex(
                    StorageInvalidUsageError, "must be formatted as FAT"
                ):
                    await self.ctrler.v2_edit_partition_POST(data)
                handler.assert_not_called()

    @parameterized.expand(
        (
            ("ext4", "fat32", False),
            ("vfat", "ext4", True),
        )
    )
    async def test_v2_edit_partition_POST_esp_multi_edit_revert(
        self, orig_fstype, intermediate_fmt, allowed
    ):
        """Reverting format=None restores original_fstype() when applied."""
        self.ctrler.model, d = make_model_and_disk()
        existing = make_partition(self.ctrler.model, d, size=1000 << 20, preserve=True)
        existing.number = 1
        fs = make_filesystem(self.ctrler.model, existing, fstype=orig_fstype)
        self.ctrler.model._orig_config = self.ctrler.model._render_actions()
        fs.preserve = True
        fs.fstype = intermediate_fmt
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, mount="/boot/efi", format=None),
        )
        with (
            mock.patch.object(self.ctrler, "partition_disk_handler") as handler,
            mock.patch.object(self.ctrler, "get_partition", return_value=existing),
        ):
            if allowed:
                await self.ctrler.v2_edit_partition_POST(data)
                handler.assert_called_once()
            else:
                with self.assertRaisesRegex(
                    StorageInvalidUsageError, "must be formatted as FAT"
                ):
                    await self.ctrler.v2_edit_partition_POST(data)
                handler.assert_not_called()

    async def test_v2_edit_partition_POST_change_pname(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, name="Foobar"),
        )

        existing = make_partition(
            self.ctrler.model, d, size=1000 << 20, partition_name="MyPart"
        )
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                with self.assertRaisesRegex(
                    StorageInvalidUsageError, "changing partition name"
                ):
                    await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_not_called()

    @parameterized.expand(((None,), ("Foobar",)))
    async def test_v2_edit_partition_POST_preserve_pname(self, name):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, name=name),
        )

        existing = make_partition(
            self.ctrler.model, d, size=1000 << 20, partition_name="Foobar"
        )
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_called_once()

    async def test_v2_edit_partition_POST_unsupported_ptable(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, boot=True),
        )
        existing = make_partition(self.ctrler.model, d, size=1000 << 20)
        d.ptable = "unsupported"
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                with self.assertRaisesRegex(
                    StorageInvalidUsageError, "unsupported partition table"
                ):
                    await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_not_called()

    @parameterized.expand(((None,), ("/test",)))
    async def test_v2_edit_partition_POST_preserve_mount(self, mount):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, mount=mount),
        )

        existing = make_partition(
            self.ctrler.model,
            d,
            size=1000 << 20,
        )
        self.ctrler.model.add_mount(
            self.ctrler.model.add_filesystem(existing, "ext4"), "/test"
        )
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_called_once()
        self.assertEqual("/test", handler.mock_calls[0].args[1]["mount"])

    async def test_v2_edit_partition_POST_remove_mountpoint(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, mount=""),
        )

        existing = make_partition(
            self.ctrler.model,
            d,
            size=1000 << 20,
        )
        self.ctrler.model.add_mount(
            self.ctrler.model.add_filesystem(existing, "ext4"), "/test"
        )
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_called_once()
        self.assertIsNone(handler.mock_calls[0].args[1]["mount"])

    async def test_v2_edit_partition_POST_change_fs(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, format="xfs"),
        )

        existing = make_partition(
            self.ctrler.model,
            d,
            size=1000 << 20,
        )
        self.ctrler.model.add_filesystem(existing, "ext4")
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_called_once()
        self.assertEqual("xfs", handler.mock_calls[0].args[1]["fstype"])

    async def test_v2_edit_partition_POST_remove_fs(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1, format=""),
        )

        existing = make_partition(
            self.ctrler.model,
            d,
            size=1000 << 20,
        )
        self.ctrler.model.add_filesystem(existing, "ext4")
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_called_once()
        self.assertIsNone(handler.mock_calls[0].args[1]["fstype"])

    async def test_v2_edit_partition_POST(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, d = make_model_and_disk()
        data = ModifyPartitionV2(
            disk_id=d.id,
            partition=Partition(number=1),
        )
        existing = make_partition(self.ctrler.model, d, size=1000 << 20)
        with mock.patch.object(self.ctrler, "partition_disk_handler") as handler:
            with mock.patch.object(self.ctrler, "get_partition", return_value=existing):
                await self.ctrler.v2_edit_partition_POST(data)
        self.assertTrue(self.ctrler.locked_probe_data)
        handler.assert_called_once()

    async def test_v2_volume_group_DELETE(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, vg = make_model_and_vg()
        with mock.patch.object(self.ctrler, "delete_volgroup") as del_volgroup:
            await self.ctrler.v2_volume_group_DELETE(id=vg.id)
        self.assertTrue(self.ctrler.locked_probe_data)
        del_volgroup.assert_called_once()

    async def test_v2_volume_group_DELETE__inexistent(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model = make_model()
        with mock.patch.object(self.ctrler, "delete_volgroup") as del_volgroup:
            with self.assertRaisesRegex(
                StorageNotFoundError, "could not find existing VG"
            ):
                await self.ctrler.v2_volume_group_DELETE(id="inexistent")
        self.assertTrue(self.ctrler.locked_probe_data)
        del_volgroup.assert_not_called()

    async def test_v2_logical_volume_DELETE(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, lv = make_model_and_lv()
        with mock.patch.object(self.ctrler, "delete_logical_volume") as del_lv:
            await self.ctrler.v2_logical_volume_DELETE(id=lv.id)
        self.assertTrue(self.ctrler.locked_probe_data)
        del_lv.assert_called_once()

    async def test_v2_logical_volume_DELETE__inexistent(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model = make_model()
        with mock.patch.object(self.ctrler, "delete_logical_volume") as del_lv:
            with self.assertRaisesRegex(
                StorageNotFoundError, "could not find existing LV"
            ):
                await self.ctrler.v2_logical_volume_DELETE(id="inexistent")
        self.assertTrue(self.ctrler.locked_probe_data)
        del_lv.assert_not_called()

    async def test_v2_raid_DELETE(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model, raid = make_model_and_raid()
        with mock.patch.object(self.ctrler, "delete_raid") as del_raid:
            await self.ctrler.v2_raid_DELETE(id=raid.id)
        self.assertTrue(self.ctrler.locked_probe_data)
        del_raid.assert_called_once()

    async def test_v2_raid_DELETE__inexistent(self):
        self.ctrler.locked_probe_data = False
        self.ctrler.model = make_model()
        with mock.patch.object(self.ctrler, "delete_raid") as del_raid:
            with self.assertRaisesRegex(
                StorageNotFoundError, "could not find existing RAID"
            ):
                await self.ctrler.v2_raid_DELETE(id="inexistent")
        self.assertTrue(self.ctrler.locked_probe_data)
        del_raid.assert_not_called()

    async def test_v2_core_boot_recovery_GET(self):
        self.ctrler.model = make_model()
        self.ctrler.model.guided_configuration = mock.Mock(
            capability=GuidedCapability.CORE_BOOT_ENCRYPTED
        )
        self.ctrler.model.set_core_boot_recovery_key("recovery")
        self.assertEqual("recovery", await self.ctrler.v2_core_boot_recovery_key_GET())

    async def test_v2_core_boot_recovery_GET__not_yet_configured(self):
        self.ctrler.model = make_model()
        self.ctrler._configured = False
        with self.assertRaisesRegex(
            StorageInvalidUsageError, "storage model is not yet configured"
        ):
            await self.ctrler.v2_core_boot_recovery_key_GET()

    async def test_v2_core_boot_recovery_GET__not_core_boot(self):
        self.ctrler.model = make_model()
        with self.assertRaisesRegex(
            StorageInvalidUsageError, "not using core boot encrypted"
        ):
            await self.ctrler.v2_core_boot_recovery_key_GET()

        self.ctrler.model.guided_configuration = mock.Mock(
            capability=GuidedCapability.DIRECT
        )

        with self.assertRaisesRegex(
            StorageInvalidUsageError, "not using core boot encrypted"
        ):
            await self.ctrler.v2_core_boot_recovery_key_GET()

    async def test_v2_core_boot_recovery_GET__not_yet_available(self):
        self.ctrler.model = make_model()
        self.ctrler.model.guided_configuration = mock.Mock(
            capability=GuidedCapability.CORE_BOOT_ENCRYPTED
        )
        with self.assertRaisesRegex(
            StorageInvalidUsageError, "recovery key is not yet available"
        ):
            await self.ctrler.v2_core_boot_recovery_key_GET()

    @parameterized.expand(
        (
            (
                [
                    snapdtypes.EncryptionFeature.PIN_AUTH,
                    snapdtypes.EncryptionFeature.PASSPHRASE_AUTH,
                ],
                [
                    CoreBootEncryptionFeature.PIN_AUTH,
                    CoreBootEncryptionFeature.PASSPHRASE_AUTH,
                ],
            ),
            (
                [snapdtypes.EncryptionFeature.PIN_AUTH],
                [CoreBootEncryptionFeature.PIN_AUTH],
            ),
            (
                [snapdtypes.EncryptionFeature.PASSPHRASE_AUTH],
                [CoreBootEncryptionFeature.PASSPHRASE_AUTH],
            ),
        )
    )
    async def test_v2_core_boot_encryption_features_GET(
        self,
        snapd_features: list[snapdtypes.EncryptionFeature],
        expected: list[CoreBootEncryptionFeature],
    ):
        self.ctrler.model = make_model()

        self.ctrler._variation_info = {
            "mimimal-enhanced-secureboot": VariationInfo(
                name="minimal-enhanced-secureboot",
                label="enhanced-secureboot-desktop",
                system=snapdtypes.SystemDetails(
                    model=snapdtypes.Model(architecture="amd64", snaps=[]),
                    label="enhanced-secureboot-desktop",
                    storage_encryption=snapdtypes.StorageEncryption(
                        support=snapdtypes.StorageEncryptionSupport.AVAILABLE,
                        storage_safety=snapdtypes.StorageSafety.PREFER_ENCRYPTED,
                        features=snapd_features,
                    ),
                ),
            ),
        }

        self.assertEqual(
            expected, await self.ctrler.v2_core_boot_encryption_features_GET()
        )

    async def test_v2_core_boot_encryption_features_GET__snapd_2_67(self):
        self.ctrler.model = make_model()

        self.ctrler._variation_info = {
            "mimimal-enhanced-secureboot": VariationInfo(
                name="minimal-enhanced-secureboot",
                label="enhanced-secureboot-desktop",
                system=snapdtypes.SystemDetails(
                    model=snapdtypes.Model(architecture="amd64", snaps=[]),
                    label="enhanced-secureboot-desktop",
                    storage_encryption=snapdtypes.StorageEncryption(
                        support=snapdtypes.StorageEncryptionSupport.AVAILABLE,
                        storage_safety=snapdtypes.StorageSafety.PREFER_ENCRYPTED,
                        features=None,
                    ),
                ),
            ),
        }

        self.assertEqual([], await self.ctrler.v2_core_boot_encryption_features_GET())

    async def test_v2_core_boot_encryption_features_GET__no_suitable_variation(self):
        self.ctrler.model = make_model()

        self.ctrler._variation_info = {}

        with self.assertRaisesRegex(
            StorageInvalidUsageError, "no suitable variation for core boot"
        ):
            await self.ctrler.v2_core_boot_encryption_features_GET()

        self.ctrler._variation_info = {
            "minimal": VariationInfo(name="minimal", label=None, system=None),
        }

        with self.assertRaisesRegex(
            StorageInvalidUsageError, "no suitable variation for core boot"
        ):
            await self.ctrler.v2_core_boot_encryption_features_GET()

    @parameterized.expand(
        (
            (
                [snapdtypes.EncryptionRequirement.VOLUMES_AUTH],
                [CoreBootEncryptionRequirement.VOLUMES_AUTH],
            ),
            (
                # No requirement
                None,
                [],
            ),
        )
    )
    async def test_v2_core_boot_encryption_requirements_GET(
        self,
        snapd_requirements: list[snapdtypes.EncryptionRequirement],
        expected: list[CoreBootEncryptionRequirement],
    ):
        self.ctrler.model = make_model()

        self.ctrler._variation_info = {
            "mimimal-enhanced-secureboot": VariationInfo(
                name="minimal-enhanced-secureboot",
                label="enhanced-secureboot-desktop",
                system=snapdtypes.SystemDetails(
                    model=snapdtypes.Model(architecture="amd64", snaps=[]),
                    label="enhanced-secureboot-desktop",
                    storage_encryption=snapdtypes.StorageEncryption(
                        support=snapdtypes.StorageEncryptionSupport.AVAILABLE,
                        storage_safety=snapdtypes.StorageSafety.PREFER_ENCRYPTED,
                        requirements=snapd_requirements,
                    ),
                ),
            ),
        }

        self.assertEqual(
            expected, await self.ctrler.v2_core_boot_encryption_requirements_GET()
        )

    async def test_v2_core_boot_encryption_requirements_GET__no_suitable_variation(
        self,
    ):
        self.ctrler.model = make_model()

        self.ctrler._variation_info = {}

        with self.assertRaisesRegex(
            StorageInvalidUsageError, "no suitable variation for core boot"
        ):
            await self.ctrler.v2_core_boot_encryption_requirements_GET()

        self.ctrler._variation_info = {
            "minimal": VariationInfo(name="minimal", label=None, system=None),
        }

        with self.assertRaisesRegex(
            StorageInvalidUsageError, "no suitable variation for core boot"
        ):
            await self.ctrler.v2_core_boot_encryption_requirements_GET()

    # Just to make sure we don't reboot/shutdown if other assertions fail.
    @mock.patch(
        "subiquity.server.controllers.storage.shutdown.arun_command",
        new=mock.AsyncMock(),
    )
    @mock.patch("subiquity.server.controllers.storage.shutdown.initiate_reboot")
    @mock.patch("subiquity.server.casper.disable_media_eject_prompt", mock.Mock())
    async def test_execute_fix_action__reboot(self, m_initiate_reboot):
        self.ctrler.model = make_model()

        # If dry_run is True, we won't call the initiate method.
        self.app.opts.dry_run = False
        await self.ctrler.execute_fix_action(
            CoreBootFixActionWithArgs(type=CoreBootFixAction.REBOOT),
            system_label=None,
        )

        m_initiate_reboot.assert_called_once()

    # Just to make sure we don't reboot/shutdown if other assertions fail.
    @mock.patch(
        "subiquity.server.controllers.storage.shutdown.arun_command",
        new=mock.AsyncMock(),
    )
    @mock.patch(
        "subiquity.server.controllers.storage.shutdown.initiate_reboot_to_fw_settings"
    )
    @mock.patch("subiquity.server.casper.disable_media_eject_prompt", mock.Mock())
    async def test_execute_fix_action__reboot_to_fw(self, m_initiate_reboot_to_fw):
        self.ctrler.model = make_model()

        # If dry_run is True, we won't call the initiate method.
        self.app.opts.dry_run = False
        await self.ctrler.execute_fix_action(
            CoreBootFixActionWithArgs(type=CoreBootFixAction.REBOOT_TO_FW_SETTINGS),
            system_label=None,
        )

        m_initiate_reboot_to_fw.assert_called_once()

    # Just to make sure we don't reboot/shutdown if other assertions fail.
    @mock.patch(
        "subiquity.server.controllers.storage.shutdown.arun_command",
        new=mock.AsyncMock(),
    )
    @mock.patch("subiquity.server.controllers.storage.shutdown.initiate_poweroff")
    @mock.patch("subiquity.server.casper.disable_media_eject_prompt", mock.Mock())
    async def test_execute_fix_action__poweroff(self, m_initiate_poweroff):
        self.ctrler.model = make_model()

        # If dry_run is True, we won't call the initiate method.
        self.app.opts.dry_run = False
        await self.ctrler.execute_fix_action(
            CoreBootFixActionWithArgs(type=CoreBootFixAction.SHUTDOWN),
            system_label=None,
        )

        m_initiate_poweroff.assert_called_once()

    async def test_v2_core_boot_fix_encryption_support(self):
        action_with_args = mock.Mock()
        with mock.patch.object(self.ctrler, "execute_fix_action") as m_fix_action:
            await self.ctrler.v2_core_boot_fix_encryption_support_POST(
                CoreBootFixEncryptionSupport(
                    action=action_with_args,
                    system_label="enhanced-secureboot-desktop",
                ),
            )
        m_fix_action.assert_called_once_with(
            action_with_args, "enhanced-secureboot-desktop"
        )

    @parameterized.expand(((True,), (False,)))
    async def test__pre_shutdown_install_started(self, zfsutils_linux_installed: bool):
        self.ctrler.reset_partition_only = False
        run = mock.patch.object(self.app.command_runner, "run")
        _all = mock.patch.object(self.ctrler.model, "_all")
        which_rv = "/usr/sbin/zpool" if zfsutils_linux_installed else None
        which = mock.patch(
            "subiquity.server.controllers.storage.shutil.which",
            return_value=which_rv,
        )
        with run as mock_run, _all, which:
            await self.ctrler._pre_shutdown()

        expected_calls = [
            mock.call(["mountpoint", "/target"]),
            mock.call(["umount", "--recursive", "/target"]),
        ]
        if zfsutils_linux_installed:
            expected_calls.append(mock.call(["zpool", "export", "-a"]))
        self.assertEqual(expected_calls, mock_run.mock_calls)

    @parameterized.expand(((True,), (False,)))
    async def test__pre_shutdown_install_not_started(
        self, zfsutils_linux_installed: bool
    ):
        async def fake_run(cmd, **kwargs):
            if cmd == ["mountpoint", "/target"]:
                raise subprocess.CalledProcessError(cmd=cmd, returncode=1)

        self.ctrler.reset_partition_only = False
        run = mock.patch.object(self.app.command_runner, "run", side_effect=fake_run)
        which_rv = "/usr/sbin/zpool" if zfsutils_linux_installed else None
        which = mock.patch(
            "subiquity.server.controllers.storage.shutil.which",
            return_value=which_rv,
        )
        with run as mock_run, which:
            await self.ctrler._pre_shutdown()

        expected_calls = [
            mock.call(["mountpoint", "/target"]),
        ]
        if zfsutils_linux_installed:
            expected_calls.append(mock.call(["zpool", "export", "-a"]))
        self.assertEqual(expected_calls, mock_run.mock_calls)

    async def test_examine_systems(self):
        # In LP: #2037723 and other similar reports, the user selects the
        # source 'ubuntu-desktop-minimal' first and then switches to
        # 'ubuntu-desktop'. The variations of those two sources are different.
        # Upon switching to the new source, we forgot to discard the old
        # variations. This lead to a crash further in the install.
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        make_disk(model)
        self.app.base_model.source.current.type = "fsimage"
        self.app.base_model.source.current.variations = {
            "minimal": CatalogEntryVariation(path="", size=1),
        }

        self.app.dr_cfg = DRConfig()
        self.app.dr_cfg.systems_dir_exists = True

        await self.ctrler._examine_systems()

        self.assertEqual(len(self.ctrler._variation_info), 1)
        self.assertEqual(self.ctrler._variation_info["minimal"].name, "minimal")

        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(path="", size=1),
        }

        await self.ctrler._examine_systems()

        self.assertEqual(len(self.ctrler._variation_info), 1)
        self.assertEqual(self.ctrler._variation_info["default"].name, "default")

    async def test_examine_systems_missing_snapd_system(self):
        # When SystemGetter.get returns no system for a variation that has a
        # snapd_system_label, the snapd system referenced by that label could
        # not be found on the source. This means the ISO is broken; the
        # variation must be skipped rather than mis-handled as a classic/dd
        # variation.
        # LP: #2167127
        self.ctrler._system_getter.get = mock.AsyncMock(return_value=(None, False))

        self.app.base_model.source.current.type = "fsimage"
        self.app.base_model.source.current.variations = {
            "core-boot": CatalogEntryVariation(
                path="", size=1, snapd_system_label="prefer-encrypted"
            ),
            "classic": CatalogEntryVariation(path="", size=1),
        }

        with self.assertLogs(
            "subiquity.server.controllers.storage", level="WARNING"
        ) as logs:
            await self.ctrler._examine_systems()

        # The broken "core-boot" variation is skipped entirely.
        self.assertNotIn("core-boot", self.ctrler._variation_info)
        # The unlabelled "classic" variation is unaffected.
        self.assertIn("classic", self.ctrler._variation_info)
        self.assertEqual(self.ctrler._variation_info["classic"].name, "classic")
        # The getter is only called for the labelled variation.
        self.ctrler._system_getter.get.assert_awaited_once()
        # A warning was emitted mentioning both the variation and its label.
        self.assertEqual(len(logs.output), 1)
        self.assertIn("core-boot", logs.output[0])
        self.assertIn("prefer-encrypted", logs.output[0])

    def test_valid_schema(self):
        """Test that the expected autoinstall JSON schema is valid"""

        JsonValidator: jsonschema.protocols.Validator = validator_for(
            StorageController.autoinstall_schema
        )

        JsonValidator.check_schema(StorageController.autoinstall_schema)

    async def test__get_system_api_error_logged(self):
        getter = SystemGetter(self.app)

        @contextlib.asynccontextmanager
        async def mounted(self, *, source_id):
            yield

        mount_mock = mock.patch(
            "subiquity.server.snapd.system_getter.SystemsDirMounter.mounted", mounted
        )

        self.app.snapdapi = snapdapi.make_api_client(
            AsyncSnapd(SnapdConnection(root="/inexistent", sock="snapd"))
        )
        json_body = {
            "type": "error",
            "status-code": 500,
            "status": "Internal Server Error",
            "result": {
                "message": "cannot load assertions for label ...",
            },
        }
        requests_mocker = requests_mock.Mocker()
        requests_mocker.get(
            "http+unix://snapd/v2/systems",
            json={
                "type": "sync",
                "status-code": 200,
                "status": "OK",
                "result": {
                    "systems": [],
                },
            },
            status_code=200,
        )
        requests_mocker.get(
            "http+unix://snapd/v2/systems/enhanced-secureboot-desktop",
            json=json_body,
            status_code=500,
        )

        with mount_mock, requests_mocker:
            with self.assertRaises(requests.exceptions.HTTPError):
                with self.assertLogs(
                    "subiquity.server.snapd.system_getter", level="WARNING"
                ) as logs:
                    await getter.get(
                        variation_name="minimal",
                        label="enhanced-secureboot-desktop",
                        source_id="default",
                    )

            self.assertIn("cannot load assertions for label", logs.output[0])

    def test_start_guided_reformat__no_in_use(self):
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        disk = make_disk(model)

        p1 = make_partition(model, disk, size=10 << 30)
        p2 = make_partition(model, disk, size=10 << 30)
        p3 = make_partition(model, disk, size=10 << 30)
        p4 = make_partition(model, disk, size=10 << 30)

        p_del_part = mock.patch.object(
            self.ctrler, "delete_partition", wraps=self.ctrler.delete_partition
        )
        p_reformat = mock.patch.object(
            self.ctrler, "reformat", wraps=self.ctrler.reformat
        )

        with p_del_part as m_del_part, p_reformat as m_reformat:
            self.ctrler.start_guided_reformat(
                GuidedStorageTargetReformat(disk_id=disk.id), disk
            )

        m_reformat.assert_called_once_with(
            disk, ptable=None, wipe="superblock-recursive"
        )
        expected_del_calls = [
            mock.call(
                p1, override_preserve=True, allow_renumbering=False, allow_moving=False
            ),
            mock.call(
                p2, override_preserve=True, allow_renumbering=False, allow_moving=False
            ),
            mock.call(
                p3, override_preserve=True, allow_renumbering=False, allow_moving=False
            ),
            mock.call(
                p4, override_preserve=True, allow_renumbering=False, allow_moving=False
            ),
        ]
        self.assertEqual(expected_del_calls, m_del_part.mock_calls)

    def test_start_guided_reformat__with_in_use(self):
        """In LP: #2083322, start_guided_reformat did not remove all the
        partitions that should have been removed. Because we were iterating
        over device._partitions and calling delete_partition in the body, we
        failed to iterate over some of the partitions."""
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        disk = make_disk(model)

        p1 = make_partition(model, disk, size=10 << 30)
        p2 = make_partition(model, disk, size=10 << 30)
        p3 = make_partition(model, disk, size=10 << 30)
        p4 = make_partition(model, disk, size=10 << 30)

        p2._is_in_use = True

        # We use wraps to ensure that the real delete_partition gets called. If
        # we just do a no-op, we won't invalidate the iterator.
        p_del_part = mock.patch.object(
            self.ctrler, "delete_partition", wraps=self.ctrler.delete_partition
        )
        p_reformat = mock.patch.object(
            self.ctrler, "reformat", wraps=self.ctrler.reformat
        )

        with p_del_part as m_del_part, p_reformat as m_reformat:
            self.ctrler.start_guided_reformat(
                GuidedStorageTargetReformat(disk_id=disk.id), disk
            )

        m_reformat.assert_not_called()
        # Not sure why we don't call with "override_preserve=True", like we do
        # in reformat.
        expected_del_calls = [mock.call(p1), mock.call(p3), mock.call(p4)]
        self.assertEqual(expected_del_calls, m_del_part.mock_calls)

    def test_start_guided_erase_install__no_free_space(self):
        self.ctrler.model = model = make_model(FirmwareType.UEFI, storage_version=2)
        disk = make_disk(model)

        p1 = make_partition(model, disk, size=10 << 30)
        make_partition(model, disk, size=-1, preserve=True)

        gap = self.ctrler.start_guided_erase_install(
            GuidedStorageTargetEraseInstall(disk_id=disk.id, partition_number=1), disk
        )

        self.assertEqual(p1.offset, gap.offset)
        self.assertEqual(p1.size, gap.size)

    def test_start_guided_erase_install__free_space_after(self):
        self.ctrler.model = model = make_model(FirmwareType.UEFI, storage_version=2)
        disk = make_disk(model)

        part = make_partition(model, disk, size=10 << 30)

        _, trailing_gap = gaps.parts_and_gaps(disk)

        gap = self.ctrler.start_guided_erase_install(
            GuidedStorageTargetEraseInstall(disk_id=disk.id, partition_number=1), disk
        )

        self.assertEqual(part.offset, gap.offset)
        self.assertEqual(part.size + trailing_gap.size, gap.size)

    def test_start_guided_erase_install__free_space_before(self):
        self.ctrler.model = model = make_model(FirmwareType.UEFI, storage_version=2)
        disk = make_disk(model)

        part = make_partition(model, disk, size=-1, offset=20 << 30)

        leading_gap, _ = gaps.parts_and_gaps(disk)

        gap = self.ctrler.start_guided_erase_install(
            GuidedStorageTargetEraseInstall(disk_id=disk.id, partition_number=1), disk
        )

        self.assertEqual(leading_gap.offset, gap.offset)
        self.assertEqual(part.size + leading_gap.size, gap.size)

    def test_start_guided_erase_install__free_space_before_and_after(self):
        self.ctrler.model = model = make_model(FirmwareType.UEFI, storage_version=2)
        disk = make_disk(model)

        part = make_partition(model, disk, size=10 << 30, offset=20 << 30)

        leading_gap, _, trailing_gap = gaps.parts_and_gaps(disk)

        gap = self.ctrler.start_guided_erase_install(
            GuidedStorageTargetEraseInstall(disk_id=disk.id, partition_number=1), disk
        )

        self.assertEqual(leading_gap.offset, gap.offset)
        self.assertEqual(part.size + leading_gap.size + trailing_gap.size, gap.size)


class TestRunAutoinstallGuided(IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = None
        self.app.snapdinfo = mock.Mock(spec=SnapdInfo)
        self.app.snapdapi = snapdapi.make_api_client(AsyncSnapd(get_fake_connection()))
        self.ctrler = StorageController(self.app)
        self.model = self.ctrler.model = make_model(FirmwareType.UEFI)

        # This is needed for examine_systems_task
        self.app.base_model.source.current.type = "fsimage"
        self.app.base_model.source.search_drivers = False
        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(path="", size=1),
            "core-boot": CatalogEntryVariation(
                path="", size=1, snapd_system_label="prefer-encrypted"
            ),
        }

    async def asyncSetUp(self):
        with mock.patch(
            "subiquity.server.snapd.system_getter.SystemsDirMounter.mount",
            new=mock.AsyncMock(return_value=(mock.Mock(), mock.AsyncMock())),
        ):
            self.ctrler._examine_systems_task.start_sync()
            await self.ctrler._examine_systems_task.wait()

    async def test_direct_use_gap__install_media(self):
        """Match directives were previously not honored when using mode: use_gap.
        This made it not possible for the OEM team to install to the
        installation media. LP: #2080608"""
        layout = {
            "name": "direct",
            "mode": "use_gap",
            "match": {
                "install-media": True,
            },
        }

        # The matcher for "install-media": True looks for
        # _has_in_use_partition.
        iso = make_disk(self.model)
        iso._has_in_use_partition = True

        make_disk(self.model)

        p_guided = mock.patch.object(self.ctrler, "guided")
        p_guided_choice_v2 = mock.patch(
            "subiquity.server.controllers.storage.GuidedChoiceV2",
            wraps=GuidedChoiceV2,
        )
        p_largest_gap = mock.patch(
            "subiquity.server.controllers.storage.gaps.largest_gap",
            wraps=gaps.largest_gap,
        )

        with (
            p_guided as m_guided,
            p_guided_choice_v2 as m_guided_choice_v2,
            p_largest_gap as m_largest_gap,
        ):
            await self.ctrler.run_autoinstall_guided(layout)

        # largest_gap will call itself recursively, so we should not expect a
        # single call to it.
        m_largest_gap.mock_calls[0] = mock.call([iso])

        m_guided.assert_called_once()
        m_guided_choice_v2.assert_called_once_with(
            target=GuidedStorageTargetUseGap(
                disk_id=iso.id, gap=gaps.largest_gap([iso]), allowed=[]
            ),
            capability=GuidedCapability.DIRECT,
            password=mock.ANY,
            recovery_key=mock.ANY,
            sizing_policy=mock.ANY,
            reset_partition=mock.ANY,
            reset_partition_size=mock.ANY,
        )

    async def test_hybrid_with_unsupported_mode(self):
        with self.assertRaisesRegex(
            AutoinstallError, "Unknown layout mode erase_install"
        ):
            await self.ctrler.run_autoinstall_guided(
                {"name": "hybrid", "mode": "erase_install"}
            )

    async def test_hybrid_use_gap_not_enabled(self):
        self.app.opts.experimental_use_gap_tpm_fde = False
        with self.assertRaisesRegex(
            AutoinstallError, "requires the --experimental-use-gap-tpm-fde flag"
        ):
            await self.ctrler.run_autoinstall_guided(
                {"name": "hybrid", "mode": "use_gap"}
            )


class TestGuided(IsolatedAsyncioTestCase):
    boot_expectations = [
        (FirmwareType.UEFI, "gpt", "/boot/efi"),
        (FirmwareType.UEFI, "msdos", "/boot/efi"),
        (FirmwareType.BIOS, "gpt", None),
        # BIOS + msdos is different
        (FirmwareType.PREP, "gpt", None),
        (FirmwareType.PREP, "msdos", None),
    ]

    async def _guided_setup(self, firmware_type, ptable, storage_version=None):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = firmware_type.value
        self.app.snapdinfo = mock.Mock(spec=SnapdInfo)
        self.controller = StorageController(self.app)
        self.controller.supports_resilient_boot = True
        self.controller._examine_systems_task.start_sync()
        self.controller.cryptoswap_options = ["a", "b"]
        self.app.dr_cfg = DRConfig()
        self.app.base_model.source.current.type = "fsimage"
        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(path="", size=1),
        }
        self.app.controllers.Source.get_handler.return_value = TrivialSourceHandler("")
        await self.controller._examine_systems_task.wait()
        self.model = make_model(firmware_type, storage_version)
        self.controller.model = self.model
        self.d1 = make_disk(self.model, ptable=ptable)

    @parameterized.expand(boot_expectations)
    async def test_guided_direct(self, firmware_type, ptable, p1mnt):
        await self._guided_setup(firmware_type, ptable)
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.DIRECT)
        )
        [d1p1, d1p2] = self.d1.partitions()
        self.assertEqual(p1mnt, d1p1.mount)
        self.assertEqual("/", d1p2.mount)
        self.assertFalse(d1p1.preserve)
        self.assertFalse(d1p2.preserve)
        self.assertIsNone(gaps.largest_gap(self.d1))

    async def test_guided_reset_partition(self):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(
                target=target, capability=GuidedCapability.DIRECT, reset_partition=True
            )
        )
        [d1p1, d1p2, d1p3] = self.d1.partitions()
        self.assertEqual("/boot/efi", d1p1.mount)
        self.assertEqual(None, d1p2.mount)
        self.assertEqual(DRY_RUN_RESET_SIZE, d1p2.size)
        self.assertEqual("/", d1p3.mount)

    async def test_fixed_reset_partition(self):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, allowed=default_capabilities
        )
        fixed_reset_size = 12 << 30
        await self.controller.guided(
            GuidedChoiceV2(
                target=target,
                capability=GuidedCapability.DIRECT,
                reset_partition=True,
                reset_partition_size=fixed_reset_size,
            )
        )
        [d1p1, d1p2, d1p3] = self.d1.partitions()
        self.assertEqual("/boot/efi", d1p1.mount)
        self.assertIsNone(d1p2.mount)
        self.assertEqual(fixed_reset_size, d1p2.size)
        self.assertEqual("/", d1p3.mount)

    async def test_guided_reset_partition_only(self):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(
                target=target, capability=GuidedCapability.DIRECT, reset_partition=True
            ),
            reset_partition_only=True,
        )
        [d1p1, d1p2] = self.d1.partitions()
        self.assertEqual(None, d1p1.mount)
        self.assertEqual(None, d1p2.mount)
        self.assertEqual(DRY_RUN_RESET_SIZE, d1p2.size)

    @parameterized.expand(
        (
            ({}, False, None),
            ({"reset-partition": True}, True, None),
            ({"reset-partition": False}, False, None),
            ({"reset-partition": "12345"}, True, 12345),
            ({"reset-partition": "10G"}, True, 10737418240),
            ({"reset-partition": 100000}, True, 100000),
        )
    )
    async def test_rest_partition_size(
        self, ai_data, reset_partition, reset_partition_size
    ):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        self.controller.guided = mock.AsyncMock()
        layout = ai_data | {"name": "direct"}
        await self.controller.run_autoinstall_guided(layout)
        guided_choice = self.controller.guided.call_args.args[0]
        self.assertEqual(guided_choice.reset_partition, reset_partition)
        self.assertEqual(guided_choice.reset_partition_size, reset_partition_size)

    async def test_guided_direct_BIOS_MSDOS(self):
        await self._guided_setup(FirmwareType.BIOS, "msdos")
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, ptable="msdos", allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.DIRECT)
        )
        [d1p1] = self.d1.partitions()
        self.assertEqual("/", d1p1.mount)
        self.assertFalse(d1p1.preserve)
        self.assertIsNone(gaps.largest_gap(self.d1))

    @parameterized.expand(boot_expectations)
    async def test_guided_lvm(self, firmware_type, ptable, p1mnt):
        await self._guided_setup(firmware_type, ptable)
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.LVM)
        )
        [d1p1, d1p2, d1p3] = self.d1.partitions()
        self.assertEqual(p1mnt, d1p1.mount)
        self.assertEqual("/boot", d1p2.mount)
        self.assertEqual(None, d1p3.mount)
        self.assertFalse(d1p1.preserve)
        self.assertFalse(d1p2.preserve)
        self.assertFalse(d1p3.preserve)
        [vg] = self.model._all(type="lvm_volgroup")
        [part] = list(vg.devices)
        self.assertEqual(d1p3, part)
        self.assertIsNone(gaps.largest_gap(self.d1))

    async def test_guided_lvm_BIOS_MSDOS(self):
        await self._guided_setup(FirmwareType.BIOS, "msdos")
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, ptable="msdos", allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.LVM)
        )
        [d1p1, d1p2] = self.d1.partitions()
        self.assertEqual("/boot", d1p1.mount)
        [vg] = self.model._all(type="lvm_volgroup")
        [part] = list(vg.devices)
        self.assertEqual(d1p2, part)
        self.assertEqual(None, d1p2.mount)
        self.assertFalse(d1p1.preserve)
        self.assertFalse(d1p2.preserve)
        self.assertIsNone(gaps.largest_gap(self.d1))

    @parameterized.expand(boot_expectations)
    async def test_guided_btrfs(self, firmware_type, ptable, p1mnt):
        await self._guided_setup(firmware_type, ptable)
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.BTRFS)
        )
        [d1p1, d1p2, d1p3] = self.d1.partitions()
        self.assertEqual(p1mnt, d1p1.mount)
        self.assertEqual("/boot", d1p2.mount)
        self.assertEqual("ext4", d1p2.fs().fstype)
        self.assertEqual("/", d1p3.mount)
        self.assertFalse(d1p1.preserve)
        self.assertFalse(d1p2.preserve)
        self.assertFalse(d1p3.preserve)
        self.assertEqual("btrfs", d1p3.fs().fstype)
        [sv_root, sv_home] = sorted(
            self.model._all(type="subvolume"), key=lambda sv: sv.name
        )
        self.assertEqual("@", sv_root.name)
        self.assertEqual("@home", sv_home.name)
        self.assertEqual(d1p3.fs(), sv_root.volume)
        self.assertEqual(d1p3.fs(), sv_home.volume)
        root_mount = self.model._mount_for_path("/")
        home_mount = self.model._mount_for_path("/home")
        self.assertEqual("subvol=@", root_mount.options)
        self.assertEqual("subvol=@home", home_mount.options)
        self.assertEqual(d1p3.fs(), root_mount.device)
        self.assertEqual(d1p3.fs(), home_mount.device)
        self.assertIsNone(gaps.largest_gap(self.d1))

    @parameterized.expand(boot_expectations)
    async def test_guided_btrfs_luks(self, firmware_type, ptable, p1mnt):
        await self._guided_setup(firmware_type, ptable)
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(
                target=target,
                capability=GuidedCapability.BTRFS_LUKS,
                password="passw0rd",
            )
        )
        [d1p1, d1p2, d1p3] = self.d1.partitions()
        self.assertEqual(p1mnt, d1p1.mount)
        self.assertEqual("/boot", d1p2.mount)
        self.assertEqual("ext4", d1p2.fs().fstype)
        self.assertIsNone(d1p3.mount)
        self.assertIsNone(d1p3.fs())
        self.assertFalse(d1p1.preserve)
        self.assertFalse(d1p2.preserve)
        self.assertFalse(d1p3.preserve)
        [dmc] = self.model.all_dm_crypts()
        self.assertEqual(d1p3, dmc.volume)
        self.assertEqual("passw0rd", dmc.key)
        fs = dmc.fs()
        self.assertEqual("btrfs", fs.fstype)
        [sv_root, sv_home] = sorted(
            self.model._all(type="subvolume"), key=lambda sv: sv.name
        )
        self.assertEqual("@", sv_root.name)
        self.assertEqual("@home", sv_home.name)
        self.assertEqual(fs, sv_root.volume)
        self.assertEqual(fs, sv_home.volume)
        root_mount = self.model._mount_for_path("/")
        home_mount = self.model._mount_for_path("/home")
        self.assertEqual("subvol=@", root_mount.options)
        self.assertEqual("subvol=@home", home_mount.options)
        self.assertEqual(fs, root_mount.device)
        self.assertEqual(fs, home_mount.device)
        self.assertIsNone(gaps.largest_gap(self.d1))

    async def test_autoinstall_guided_btrfs(self):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        await self.controller.run_autoinstall_guided({"name": "btrfs"})
        [d1p1, d1p2, d1p3] = self.d1.partitions()
        self.assertEqual("/boot/efi", d1p1.mount)
        self.assertEqual("/boot", d1p2.mount)
        self.assertEqual("/", d1p3.mount)
        self.assertEqual("btrfs", d1p3.fs().fstype)
        [sv_root, sv_home] = sorted(
            self.model._all(type="subvolume"), key=lambda sv: sv.name
        )
        self.assertEqual("@", sv_root.name)
        self.assertEqual("@home", sv_home.name)
        root_mount = self.model._mount_for_path("/")
        home_mount = self.model._mount_for_path("/home")
        self.assertEqual("subvol=@", root_mount.options)
        self.assertEqual("subvol=@home", home_mount.options)

    async def test_autoinstall_guided_btrfs_luks(self):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        await self.controller.run_autoinstall_guided(
            {"name": "btrfs", "password": "passw0rd"}
        )
        [d1p1, d1p2, d1p3] = self.d1.partitions()
        self.assertEqual("/boot/efi", d1p1.mount)
        self.assertEqual("/boot", d1p2.mount)
        self.assertIsNone(d1p3.mount)
        [dmc] = self.model.all_dm_crypts()
        self.assertEqual("btrfs", dmc.fs().fstype)
        [sv_root, sv_home] = sorted(
            self.model._all(type="subvolume"), key=lambda sv: sv.name
        )
        self.assertEqual("@", sv_root.name)
        self.assertEqual("@home", sv_home.name)
        root_mount = self.model._mount_for_path("/")
        home_mount = self.model._mount_for_path("/home")
        self.assertEqual("subvol=@", root_mount.options)
        self.assertEqual("subvol=@home", home_mount.options)

    @parameterized.expand(
        (
            ("lvm", None, GuidedCapability.LVM),
            ("lvm", "passw0rd", GuidedCapability.LVM_LUKS),
            ("zfs", None, GuidedCapability.ZFS),
            ("zfs", "passw0rd", GuidedCapability.ZFS_LUKS_KEYSTORE),
            ("btrfs", None, GuidedCapability.BTRFS),
            ("btrfs", "passw0rd", GuidedCapability.BTRFS_LUKS),
        )
    )
    async def test_autoinstall_guided_capability(self, name, password, capability):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        self.controller.guided = mock.AsyncMock()
        layout = {"name": name}
        if password is not None:
            layout["password"] = password
        await self.controller.run_autoinstall_guided(layout)
        guided_choice = self.controller.guided.call_args.args[0]
        self.assertEqual(capability, guided_choice.capability)

    @parameterized.expand((("lvm",), ("zfs",), ("btrfs",), ("direct",), ("dd",)))
    async def test_autoinstall_guided_recovery_key_without_password(self, name):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        with self.assertRaisesRegex(Exception, "recovery_key can only be used"):
            await self.controller.run_autoinstall_guided(
                {"name": name, "recovery-key": True}
            )

    async def test_autoinstall_guided_btrfs_luks_recovery_key(self):
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        await self.controller.run_autoinstall_guided(
            {"name": "btrfs", "password": "passw0rd", "recovery-key": True}
        )
        [dmc] = self.model.all_dm_crypts()
        self.assertIsNotNone(dmc.recovery_key)

    @parameterized.expand(
        [
            (*be, needs_ext4_boot)
            for be, needs_ext4_boot in itertools.product(
                boot_expectations, (False, True)
            )
        ]
    )
    async def test_guided_zfs(self, firmware_type, ptable, p1mnt, needs_ext4_boot):
        await self._guided_setup(firmware_type, ptable)
        with (
            mock.patch.object(
                Requirements.BOOT_EXT4,
                "platform_applies_to",
                lambda m: True,
            ),
            mock.patch.object(
                Requirements.BOOT_EXT4,
                "layout_applies_to",
                lambda m: needs_ext4_boot,
            ),
        ):
            await self.controller.guided(
                GuidedChoiceV2(
                    target=GuidedStorageTargetReformat(
                        disk_id=self.d1.id, allowed=default_capabilities
                    ),
                    capability=GuidedCapability.ZFS,
                )
            )
        [firmware, boot, swap, root] = self.d1.partitions()
        self.assertEqual(p1mnt, firmware.mount)
        self.assertIsNone(root.mount)
        self.assertFalse(firmware.preserve)
        self.assertFalse(boot.preserve)
        self.assertFalse(swap.preserve)
        self.assertFalse(root.preserve)
        self.assertEqual("swap", swap.fs().fstype)
        [rpool] = self.model._all(type="zpool", pool="rpool")
        self.assertIsNone(rpool.path)
        self.assertEqual([root], rpool.vdevs)
        self.assertIsNone(rpool.encryption_style)
        self.assertIsNone(rpool.keyfile)
        if needs_ext4_boot:
            self.assertIsNotNone(boot.mount)
            self.assertEqual([], self.model._all(type="zpool", pool="bpool"))
            boot_mount = self.model._mount_for_path("/boot")
            self.assertEqual("ext4", boot_mount.fstype)
        else:
            self.assertIsNone(boot.mount)
            [bpool] = self.model._all(type="zpool", pool="bpool")
            self.assertIsNone(bpool.path)
            self.assertEqual([boot], bpool.vdevs)
            zfs_boot = self.model._mount_for_path("/boot")
            self.assertEqual("zfs", zfs_boot.type)
        zfs_rootfs = self.model._mount_for_path("/")
        self.assertEqual("zfs", zfs_rootfs.type)

        [userdata] = self.model._all(type="zfs", volume="USERDATA")
        [userdata_home] = self.model._all(type="zfs", path="/home")
        [userdata_root] = self.model._all(type="zfs", path="/root")

    @parameterized.expand(
        [
            (*be, needs_ext4_boot)
            for be, needs_ext4_boot in itertools.product(
                boot_expectations, (False, True)
            )
        ]
    )
    async def test_guided_zfs_luks_keystore(
        self, firmware_type, ptable, p1mnt, needs_ext4_boot
    ):
        await self._guided_setup(firmware_type, ptable)
        with (
            mock.patch.object(
                Requirements.BOOT_EXT4,
                "platform_applies_to",
                lambda m: True,
            ),
            mock.patch.object(
                Requirements.BOOT_EXT4,
                "layout_applies_to",
                lambda m: needs_ext4_boot,
            ),
        ):
            await self.controller.guided(
                GuidedChoiceV2(
                    target=GuidedStorageTargetReformat(
                        disk_id=self.d1.id, allowed=default_capabilities
                    ),
                    capability=GuidedCapability.ZFS_LUKS_KEYSTORE,
                    password="passw0rd",
                )
            )
        [firmware, boot, swap, root] = self.d1.partitions()
        self.assertEqual(p1mnt, firmware.mount)
        self.assertIsNone(root.mount)
        self.assertFalse(firmware.preserve)
        self.assertFalse(boot.preserve)
        self.assertFalse(swap.preserve)
        self.assertFalse(root.preserve)
        self.assertIsNone(swap.fs())
        [dmc] = self.model.all_dm_crypts()
        self.assertEqual("/dev/urandom", dmc.keyfile)
        self.assertEqual(["a", "b"], dmc.options)
        self.assertEqual("swap", dmc.fs().fstype)
        [rpool] = self.model._all(type="zpool", pool="rpool")
        self.assertIsNone(rpool.path)
        self.assertEqual([root], rpool.vdevs)
        self.assertEqual("luks_keystore", rpool.encryption_style)
        with open(rpool.keyfile) as fp:
            self.assertEqual("passw0rd", fp.read())
            # a tempfile is created outside of normal test tempfiles,
            # clean that up
            Path(rpool.keyfile).unlink()
        if needs_ext4_boot:
            self.assertIsNotNone(boot.mount)
            self.assertEqual([], self.model._all(type="zpool", pool="bpool"))
            boot_mount = self.model._mount_for_path("/boot")
            self.assertEqual("ext4", boot_mount.fstype)
        else:
            self.assertIsNone(boot.mount)
            [bpool] = self.model._all(type="zpool", pool="bpool")
            self.assertIsNone(bpool.path)
            self.assertEqual([boot], bpool.vdevs)
            zfs_boot = self.model._mount_for_path("/boot")
            self.assertEqual("zfs", zfs_boot.type)
        zfs_rootfs = self.model._mount_for_path("/")
        self.assertEqual("zfs", zfs_rootfs.type)

    async def test_guided_zfs_BIOS_MSDOS(self):
        await self._guided_setup(FirmwareType.BIOS, "msdos")
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, ptable="msdos", allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.ZFS)
        )
        [boot, swap, root] = self.d1.partitions()
        self.assertIsNone(boot.mount)
        self.assertIsNone(root.mount)
        self.assertFalse(boot.preserve)
        self.assertFalse(swap.preserve)
        self.assertFalse(root.preserve)
        self.assertEqual("swap", swap.fs().fstype)
        [rpool] = self.model._all(type="zpool", pool="rpool")
        self.assertIsNone(rpool.path)
        self.assertEqual([root], rpool.vdevs)
        [bpool] = self.model._all(type="zpool", pool="bpool")
        self.assertIsNone(bpool.path)
        self.assertEqual([boot], bpool.vdevs)
        zfs_rootfs = self.model._mount_for_path("/")
        self.assertEqual("zfs", zfs_rootfs.type)
        zfs_boot = self.model._mount_for_path("/boot")
        self.assertEqual("zfs", zfs_boot.type)

    @mock.patch("subiquity.server.controllers.storage.swap.suggested_swapsize")
    async def test_guided_zfs_swap_size_lp_2034939(self, suggested):
        suggested.return_value = (1 << 30) + 1
        # crash due to add_partition for swap with unaligned size
        await self._guided_setup(FirmwareType.UEFI, "gpt")
        target = GuidedStorageTargetReformat(
            disk_id=self.d1.id, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.ZFS)
        )
        # just checking that this doesn't throw

    async def _guided_side_by_side(self, fwt, ptable):
        await self._guided_setup(fwt, ptable, storage_version=2)
        self.controller.add_boot_disk(self.d1)
        for p in self.d1._partitions:
            p.preserve = True
            if fwt == FirmwareType.UEFI:
                # let it pass the is_esp check
                p._info = FakeStorageInfo(size=p.size)
                p._info.raw["ID_PART_ENTRY_TYPE"] = str(0xEF)
        # Make it more interesting with other partitions.
        # Also create the extended part if needed.
        g = gaps.largest_gap(self.d1)
        make_partition(
            self.model, self.d1, preserve=True, size=10 << 30, offset=g.offset
        )
        if ptable == "msdos":
            g = gaps.largest_gap(self.d1)
            make_partition(
                self.model,
                self.d1,
                preserve=True,
                flag="extended",
                size=g.size,
                offset=g.offset,
            )
            g = gaps.largest_gap(self.d1)
            make_partition(
                self.model,
                self.d1,
                preserve=True,
                flag="logical",
                size=10 << 30,
                offset=g.offset,
            )

    @parameterized.expand(
        [
            (fwt, pt, flag)
            for fwt in list(FirmwareType)
            for pt, flag in (("msdos", "logical"), ("gpt", None))
        ]
    )
    async def test_guided_direct_side_by_side(self, fwt, pt, flag):
        await self._guided_side_by_side(fwt, pt)
        parts_before = self.d1._partitions.copy()
        gap = gaps.largest_gap(self.d1)
        target = GuidedStorageTargetUseGap(
            disk_id=self.d1.id, gap=gap, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.DIRECT)
        )
        parts_after = gaps.parts_and_gaps(self.d1)[:-1]
        self.assertEqual(parts_before, parts_after)
        p = gaps.parts_and_gaps(self.d1)[-1]
        self.assertEqual("/", p.mount)
        self.assertEqual(flag, p.flag)

    @parameterized.expand(
        [
            (fwt, pt, flag)
            for fwt in list(FirmwareType)
            for pt, flag in (("msdos", "logical"), ("gpt", None))
        ]
    )
    async def test_guided_lvm_side_by_side(self, fwt, pt, flag):
        await self._guided_side_by_side(fwt, pt)
        parts_before = self.d1._partitions.copy()
        gap = gaps.largest_gap(self.d1)
        target = GuidedStorageTargetUseGap(
            disk_id=self.d1.id, gap=gap, allowed=default_capabilities
        )
        await self.controller.guided(
            GuidedChoiceV2(target=target, capability=GuidedCapability.LVM)
        )
        parts_after = gaps.parts_and_gaps(self.d1)[:-2]
        self.assertEqual(parts_before, parts_after)
        p_boot, p_data = gaps.parts_and_gaps(self.d1)[-2:]
        self.assertEqual("/boot", p_boot.mount)
        self.assertEqual(flag, p_boot.flag)
        self.assertEqual(None, p_data.mount)
        self.assertEqual(flag, p_data.flag)


class TestLayout(IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = None
        self.ctrler = StorageController(app=self.app)

    @parameterized.expand([("reformat_disk",), ("use_gap",)])
    async def test_good_modes(self, mode):
        self.ctrler.validate_layout_mode(mode)

    @parameterized.expand([("resize_biggest",), ("use_free",)])
    async def test_bad_modes(self, mode):
        with self.assertRaises(ValueError):
            self.ctrler.validate_layout_mode(mode)

    @parameterized.expand([(True, None), (True, "gpt"), (True, "msdos"), (False, None)])
    async def test_autoinstall__reformat_with_ptable(self, include_ptable, ptable):
        self.ctrler.model = make_model()

        make_disk(self.ctrler.model, id="dev-sdc"),

        layout = {
            "name": "direct",
            "mode": "reformat_disk",
        }

        if include_ptable:
            layout["ptable"] = ptable

        p_guided = mock.patch.object(self.ctrler, "guided")
        p_reformat = mock.patch(
            "subiquity.server.controllers.storage.GuidedStorageTargetReformat"
        )
        p_has_valid_variation = mock.patch.object(
            self.ctrler, "has_valid_non_core_boot_variation", return_value=True
        )

        with p_guided as m_guided, p_reformat as m_reformat, p_has_valid_variation:
            await self.ctrler.run_autoinstall_guided(layout)

        expected_ptable = ptable if include_ptable else None
        m_reformat.assert_called_once_with(
            disk_id="dev-sdc", ptable=expected_ptable, allowed=[]
        )
        m_guided.assert_called_once()


class TestGuidedV2(IsolatedAsyncioTestCase):
    async def _setup(self, firmware_type, ptable, fix_bios=True, **kw):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = firmware_type.value
        self.app.snapdinfo = mock.Mock(spec=SnapdInfo)
        self.ctrler = StorageController(app=self.app)
        self.ctrler.calculate_suggested_install_min = mock.Mock()
        self.ctrler.calculate_suggested_install_min.return_value = 10 << 30
        self.ctrler.model = self.model = make_model(firmware_type)
        self.ctrler._examine_systems_task.start_sync()
        self.app.dr_cfg = DRConfig()
        self.app.base_model.source.current.type = "fsimage"
        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(path="", size=1),
        }
        self.app.controllers.Source.get_handler.return_value = TrivialSourceHandler("")
        await self.ctrler._examine_systems_task.wait()
        self.disk = make_disk(self.model, ptable=ptable, **kw)
        self.model.storage_version = 2
        self.fs_probe = {}
        self.ctrler.model._probe_data = {
            "blockdev": {},
            "filesystem": self.fs_probe,
        }
        self.ctrler._probe_task.task = mock.Mock()
        self.ctrler._probe_firmware_task.task = mock.Mock()
        self.ctrler._examine_systems_task.task = mock.Mock()
        self.ctrler._examined_source_count = self.ctrler._source_configured_count
        if firmware_type == FirmwareType.BIOS and ptable != "msdos" and fix_bios:
            make_partition(
                self.model,
                self.disk,
                preserve=True,
                flag="bios_grub",
                size=1 << 20,
                offset=1 << 20,
            )

    async def setup_core_boot_use_gap(self) -> GuidedChoiceV2:
        await self._setup(FirmwareType.UEFI, "gpt", fix_bios=True, size=100 << 30)
        make_partition(self.model, self.disk, preserve=True, size=50 << 30)
        self.ctrler._variation_info["core"] = VariationInfo(
            name="core",
            label="system",
            system=snapdtypes.SystemDetails(
                label="system",
                volumes={
                    "pc": snapdtypes.Volume(
                        schema="gpt", structure=[], bootloader="grub"
                    ),
                },
                model=mock.Mock(),
            ),
            capability_info=CapabilityInfo(
                allowed=[GuidedCapability.CORE_BOOT_ENCRYPTED]
            ),
        )
        self.ctrler._info = self.ctrler._variation_info["core"]

        target = GuidedStorageTargetUseGap(
            disk_id=self.disk.id,
            gap=labels.for_client(gaps.largest_gap(self.disk)),
        )
        return GuidedChoiceV2(
            target=target, capability=GuidedCapability.CORE_BOOT_ENCRYPTED
        )

    @parameterized.expand(firmware_types_and_ptables)
    async def test_blank_disk(self, firmware_type, ptable):
        # blank disks should not report a UseGap case
        await self._setup(firmware_type, ptable, fix_bios=False)
        expected = [
            GuidedStorageTargetReformat(
                disk_id=self.disk.id, allowed=default_capabilities
            ),
            GuidedStorageTargetManual(),
        ]
        resp = await self.ctrler.v2_guided_GET()
        self.assertEqual(expected, resp.targets)
        self.assertEqual(ProbeStatus.DONE, resp.status)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_probing(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable, fix_bios=False)
        self.ctrler._probe_task.task = None
        resp = await self.ctrler.v2_guided_GET()
        self.assertEqual([], resp.targets)
        self.assertEqual(ProbeStatus.PROBING, resp.status)

    async def test_manual(self):
        await self._setup(FirmwareType.UEFI, "gpt")
        guided_get_resp = await self.ctrler.v2_guided_GET()
        [reformat, manual] = guided_get_resp.targets
        self.assertEqual(manual, GuidedStorageTargetManual())
        data = GuidedChoiceV2(target=reformat, capability=manual.allowed[0])
        # POSTing the manual choice doesn't change anything
        await self.ctrler.v2_guided_POST(data=data)
        guided_get_resp = await self.ctrler.v2_guided_GET()
        self.assertEqual([reformat, manual], guided_get_resp.targets)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_small_blank_disk_1GiB(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable, size=1 << 30)
        resp = await self.ctrler.v2_guided_GET()
        expected = [
            GuidedStorageTargetReformat(
                disk_id=self.disk.id,
                allowed=[],
                disallowed=default_capabilities_disallowed_too_small,
            ),
            GuidedStorageTargetManual(),
        ]
        self.assertEqual(expected, resp.targets)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_small_blank_disk_1MiB(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable, size=1 << 20)
        resp = await self.ctrler.v2_guided_GET()

        reformat = GuidedStorageTargetReformat(
            disk_id=self.disk.id,
            allowed=[],
            disallowed=default_capabilities_disallowed_too_small,
        )
        manual = GuidedStorageTargetManual()

        # depending on firmware-type/ptable combo, GuidedStorageTargetReformat
        # may show up but it will all be disallowed.
        for target in resp.targets:
            if isinstance(target, GuidedStorageTargetManual):
                self.assertEqual(target, manual)
            elif isinstance(target, GuidedStorageTargetReformat):
                self.assertEqual(target, reformat)
            else:
                raise Exception(f"unexpected target {target}")

    @parameterized.expand(firmware_types_and_ptables)
    async def test_used_half_disk(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable, size=100 << 30)
        p = make_partition(self.model, self.disk, preserve=True, size=50 << 30)
        gap_offset = p.size + p.offset
        self.fs_probe[p._path()] = {"ESTIMATED_MIN_SIZE": 1 << 20}
        resp = await self.ctrler.v2_guided_GET()

        reformat = resp.targets.pop(0)
        self.assertEqual(
            GuidedStorageTargetReformat(
                disk_id=self.disk.id, allowed=default_capabilities
            ),
            reformat,
        )

        use_gap = resp.targets.pop(0)
        self.assertEqual(self.disk.id, use_gap.disk_id)
        self.assertEqual(gap_offset, use_gap.gap.offset)

        resize = resp.targets.pop(0)
        self.assertEqual(self.disk.id, resize.disk_id)
        self.assertEqual(p.number, resize.partition_number)
        self.assertTrue(isinstance(resize, GuidedStorageTargetResize))
        self.assertEqual(1, len(resp.targets))

    @parameterized.expand(firmware_types_and_ptables)
    async def test_used_half_disk_mounted(self, firmware_type, ptable):
        # When a partition is already mounted, it can't be resized.
        await self._setup(firmware_type, ptable, size=100 << 30)
        p = make_partition(
            self.model, self.disk, preserve=True, size=50 << 30, is_in_use=True
        )
        self.fs_probe[p._path()] = {"ESTIMATED_MIN_SIZE": 1 << 20}
        resp = await self.ctrler.v2_guided_GET()

        reformat = resp.targets.pop(0)
        self.assertEqual(
            GuidedStorageTargetReformat(
                disk_id=self.disk.id, allowed=default_capabilities
            ),
            reformat,
        )
        self.assertEqual(1, len(resp.targets))

    @parameterized.expand(firmware_types_and_ptables)
    async def test_used_full_disk(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable)
        p = make_partition(
            self.model, self.disk, preserve=True, size=gaps.largest_gap_size(self.disk)
        )
        self.fs_probe[p._path()] = {"ESTIMATED_MIN_SIZE": 1 << 20}
        resp = await self.ctrler.v2_guided_GET()
        reformat = resp.targets.pop(0)
        self.assertEqual(
            GuidedStorageTargetReformat(
                disk_id=self.disk.id, allowed=default_capabilities
            ),
            reformat,
        )

        resize = resp.targets.pop(0)
        self.assertEqual(self.disk.id, resize.disk_id)
        self.assertEqual(p.number, resize.partition_number)
        self.assertTrue(isinstance(resize, GuidedStorageTargetResize))
        self.assertEqual(1, len(resp.targets))

    @parameterized.expand(firmware_types_and_ptables)
    async def test_weighted_split(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable, size=250 << 30)
        # add an extra, filler, partition so that there is no use_gap result
        make_partition(self.model, self.disk, preserve=True, size=9 << 30)
        p = make_partition(self.model, self.disk, preserve=True, size=240 << 30)
        self.fs_probe[p._path()] = {"ESTIMATED_MIN_SIZE": 40 << 30}
        self.ctrler.calculate_suggested_install_min.return_value = 10 << 30
        resp = await self.ctrler.v2_guided_GET()
        possible = [t for t in resp.targets if t.allowed]
        reformat = possible.pop(0)
        self.assertEqual(
            GuidedStorageTargetReformat(
                disk_id=self.disk.id, allowed=default_capabilities
            ),
            reformat,
        )

        if ptable != "vtoc" or firmware_type == FirmwareType.NONE:
            # VTOC has primary_part_limit=3
            resize = possible.pop(0)
            expected = GuidedStorageTargetResize(
                disk_id=self.disk.id,
                partition_number=p.number,
                new_size=200 << 30,
                minimum=50 << 30,
                recommended=200 << 30,
                maximum=230 << 30,
                allowed=default_capabilities,
            )
            self.assertEqual(expected, resize)
        self.assertEqual(1, len(possible))

    @parameterized.expand(firmware_types_and_ptables)
    async def test_half_disk_reformat(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable, size=100 << 30)
        p = make_partition(self.model, self.disk, preserve=True, size=50 << 30)
        self.fs_probe[p._path()] = {"ESTIMATED_MIN_SIZE": 1 << 20}

        guided_get_resp = await self.ctrler.v2_guided_GET()
        reformat = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(reformat, GuidedStorageTargetReformat))

        use_gap = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(use_gap, GuidedStorageTargetUseGap))

        resize = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(resize, GuidedStorageTargetResize))

        data = GuidedChoiceV2(target=reformat, capability=GuidedCapability.DIRECT)
        expected_config = copy.copy(data)
        resp = await self.ctrler.v2_guided_POST(data=data)
        self.assertEqual(expected_config, resp.configured)

        resp = await self.ctrler.v2_GET()
        self.assertFalse(resp.need_root)
        self.assertFalse(resp.need_boot)
        self.assertEqual(1, len(guided_get_resp.targets))

    async def test_v2_GET_populates_requirements(self):
        await self._setup(FirmwareType.UEFI, "gpt")
        statuses = [
            StorageRequirementStatus(
                kind=GuidanceMessageKind.BOOT_ON_SIMPLE_SETUP,
                satisfied=False,
            )
        ]
        with mock.patch.object(Requirements, "for_client", return_value=statuses):
            resp = await self.ctrler.v2_GET()
        self.assertEqual(resp.requirements, statuses)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_half_disk_use_gap(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable, size=100 << 30)
        p = make_partition(self.model, self.disk, preserve=True, size=50 << 30)
        self.fs_probe[p._path()] = {"ESTIMATED_MIN_SIZE": 1 << 20}

        resp = await self.ctrler.v2_GET()
        [orig_p, g] = resp.disks[0].partitions[-2:]

        guided_get_resp = await self.ctrler.v2_guided_GET()
        reformat = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(reformat, GuidedStorageTargetReformat))

        use_gap = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(use_gap, GuidedStorageTargetUseGap))
        self.assertEqual(g, use_gap.gap)
        data = GuidedChoiceV2(target=use_gap, capability=GuidedCapability.DIRECT)
        expected_config = copy.copy(data)
        resp = await self.ctrler.v2_guided_POST(data=data)
        self.assertEqual(expected_config, resp.configured)

        resize = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(resize, GuidedStorageTargetResize))

        resp = await self.ctrler.v2_GET()
        existing_part = [
            p
            for p in resp.disks[0].partitions
            if getattr(p, "number", None) == orig_p.number
        ][0]
        self.assertEqual(orig_p, existing_part)
        self.assertFalse(resp.need_root)
        self.assertFalse(resp.need_boot)
        self.assertEqual(1, len(guided_get_resp.targets))

    @parameterized.expand(firmware_types_and_ptables)
    async def test_half_disk_resize(self, firmware_type, ptable):
        await self._setup(firmware_type, ptable, size=100 << 30)
        p = make_partition(self.model, self.disk, preserve=True, size=50 << 30)
        self.fs_probe[p._path()] = {"ESTIMATED_MIN_SIZE": 1 << 20}

        resp = await self.ctrler.v2_GET()
        [orig_p, g] = resp.disks[0].partitions[-2:]

        guided_get_resp = await self.ctrler.v2_guided_GET()
        reformat = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(reformat, GuidedStorageTargetReformat))

        use_gap = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(use_gap, GuidedStorageTargetUseGap))

        resize = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(resize, GuidedStorageTargetResize))
        p_expected = copy.copy(orig_p)
        p_expected.size = resize.new_size = 20 << 30
        p_expected.resize = True
        data = GuidedChoiceV2(target=resize, capability=GuidedCapability.DIRECT)
        expected_config = copy.copy(data)
        resp = await self.ctrler.v2_guided_POST(data=data)
        self.assertEqual(expected_config, resp.configured)

        resp = await self.ctrler.v2_GET()
        existing_part = [
            p
            for p in resp.disks[0].partitions
            if getattr(p, "number", None) == orig_p.number
        ][0]
        self.assertEqual(p_expected, existing_part)
        self.assertFalse(resp.need_root)
        self.assertFalse(resp.need_boot)
        self.assertEqual(1, len(guided_get_resp.targets))

    @parameterized.expand(
        [
            [10],
            [20],
            [25],
            [30],
            [50],
            [100],
            [250],
            [1000],
            [1024],
        ]
    )
    async def test_lvm_20G_bad_offset(self, disk_size):
        disk_size = disk_size << 30
        await self._setup(FirmwareType.BIOS, "gpt", size=disk_size)

        guided_get_resp = await self.ctrler.v2_guided_GET()

        reformat = guided_get_resp.targets.pop(0)
        self.assertTrue(isinstance(reformat, GuidedStorageTargetReformat))

        data = GuidedChoiceV2(target=reformat, capability=GuidedCapability.LVM)

        expected_config = copy.copy(data)
        resp = await self.ctrler.v2_guided_POST(data=data)
        self.assertEqual(expected_config, resp.configured)

        resp = await self.ctrler.v2_GET()
        parts = resp.disks[0].partitions

        for p in parts:
            self.assertEqual(0, p.offset % (1 << 20), p)
            self.assertEqual(0, p.size % (1 << 20), p)

        for i in range(len(parts) - 1):
            self.assertEqual(parts[i + 1].offset, parts[i].offset + parts[i].size)
        self.assertEqual(
            disk_size - (1 << 20), parts[-1].offset + parts[-1].size, disk_size
        )

    async def _sizing_setup(self, firmware_type, ptable, disk_size, policy):
        await self._setup(firmware_type, ptable, size=disk_size)

        resp = await self.ctrler.v2_guided_GET()
        reformat = [
            target
            for target in resp.targets
            if isinstance(target, GuidedStorageTargetReformat)
        ][0]
        data = GuidedChoiceV2(
            target=reformat, capability=GuidedCapability.LVM, sizing_policy=policy
        )
        await self.ctrler.v2_guided_POST(data=data)
        resp = await self.ctrler.GET()

        [vg] = matching_dicts(resp.config, type="lvm_volgroup")
        [part_id] = vg["devices"]
        [part] = matching_dicts(resp.config, id=part_id)
        part_size = part["size"]  # already an int
        [lvm_partition] = matching_dicts(resp.config, type="lvm_partition")
        size = dehumanize_size(lvm_partition["size"])
        return size, part_size

    @parameterized.expand(firmware_types_and_ptables)
    async def test_scaled_disk(self, firmware_type, ptable):
        size, part_size = await self._sizing_setup(
            firmware_type, ptable, 50 << 30, SizingPolicy.SCALED
        )
        # expected to be about half, differing by boot and ptable types
        self.assertLess(20 << 30, size)
        self.assertLess(size, 30 << 30)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_unscaled_disk(self, firmware_type, ptable):
        size, part_size = await self._sizing_setup(
            firmware_type, ptable, 50 << 30, SizingPolicy.ALL
        )
        # there is some subtle differences in sizing depending on
        # ptable/firmware_type and how the rounding goes
        self.assertLess(part_size - (5 << 20), size)
        self.assertLess(size, part_size)
        # but we should using most of the disk, minus boot partition(s)
        self.assertLess(45 << 30, size)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_in_use(self, firmware_type, ptable):
        # Disks with "in use" partitions allow a reformat if there is
        # enough space on the rest of the disk.
        await self._setup(firmware_type, ptable, fix_bios=True)
        make_partition(
            self.model, self.disk, preserve=True, size=4 << 30, is_in_use=True
        )
        expected = [
            GuidedStorageTargetReformat(
                disk_id=self.disk.id, allowed=default_capabilities
            ),
            GuidedStorageTargetManual(),
        ]
        resp = await self.ctrler.v2_guided_GET()
        self.assertEqual(expected, resp.targets)
        self.assertEqual(ProbeStatus.DONE, resp.status)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_in_use_full(self, firmware_type, ptable):
        # Disks with "in use" partitions allow a reformat (but not
        # usegap) if there is enough space on the rest of the disk,
        # even if the disk is full of other partitions.
        await self._setup(firmware_type, ptable, fix_bios=True)
        make_partition(
            self.model, self.disk, preserve=True, size=4 << 30, is_in_use=True
        )
        make_partition(
            self.model, self.disk, preserve=True, size=gaps.largest_gap_size(self.disk)
        )
        expected = [
            GuidedStorageTargetReformat(
                disk_id=self.disk.id, allowed=default_capabilities
            ),
            GuidedStorageTargetManual(),
        ]
        resp = await self.ctrler.v2_guided_GET()
        self.assertEqual(expected, resp.targets)
        self.assertEqual(ProbeStatus.DONE, resp.status)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_in_use_too_small(self, firmware_type, ptable):
        # Disks with "in use" partitions do not allow a reformat if
        # there is not enough space on the rest of the disk.
        await self._setup(firmware_type, ptable, fix_bios=True, size=25 << 30)
        make_partition(
            self.model, self.disk, preserve=True, size=23 << 30, is_in_use=True
        )
        make_partition(
            self.model, self.disk, preserve=True, size=gaps.largest_gap_size(self.disk)
        )
        resp = await self.ctrler.v2_guided_GET()
        expected = [
            GuidedStorageTargetReformat(
                disk_id=self.disk.id,
                allowed=[],
                disallowed=default_capabilities_disallowed_too_small,
            ),
            GuidedStorageTargetManual(),
        ]
        self.assertEqual(expected, resp.targets)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_in_use_reformat_and_gap(self, firmware_type, ptable):
        # Disks with "in use" partitions allow both a reformat and a
        # usegap if there is an in use partition, another partition
        # and a big enough gap.
        await self._setup(firmware_type, ptable, fix_bios=True)
        make_partition(
            self.model, self.disk, preserve=True, size=4 << 30, is_in_use=True
        )
        make_partition(
            self.model,
            self.disk,
            preserve=True,
            size=gaps.largest_gap_size(self.disk) // 2,
        )
        expected = [
            GuidedStorageTargetReformat(
                disk_id=self.disk.id, allowed=default_capabilities
            ),
            GuidedStorageTargetManual(),
        ]
        # VTOC does not have enough room for an ESP + 3 partitions, presumably.
        if ptable != "vtoc" or firmware_type == FirmwareType.NONE:
            expected.insert(
                1,
                GuidedStorageTargetUseGap(
                    disk_id=self.disk.id,
                    allowed=default_capabilities,
                    gap=labels.for_client(gaps.largest_gap(self.disk)),
                ),
            )
        resp = await self.ctrler.v2_guided_GET()
        self.assertEqual(expected, resp.targets)
        self.assertEqual(ProbeStatus.DONE, resp.status)

    @parameterized.expand(
        (
            (1, 4, True, True),
            (1, 4, False, True),
            (4, 4, True, False),
            (4, 4, False, False),
            (3, 4, False, True),
            (3, 4, True, False),
            (127, 128, True, False),
            (127, 128, False, True),
        )
    )
    async def test_available_use_gap_scenarios(
        self,
        existing_primaries: int,
        max_primaries: int,
        create_boot_part: bool,
        expected_scenario: bool,
    ):
        await self._setup(FirmwareType.NONE, "gpt", fix_bios=True)
        install_min = self.ctrler.calculate_suggested_install_min()

        for _ in range(existing_primaries):
            make_partition(self.model, self.disk, preserve=True, size=4 << 20)

        p_max_primaries = mock.patch.object(
            self.ctrler.model._partition_alignment_data["gpt"],
            "primary_part_limit",
            max_primaries,
        )
        if create_boot_part:
            boot_plan = boot.CreatePartPlan(mock.Mock(), mock.Mock(), mock.Mock())
        else:
            boot_plan = boot.NoOpBootPlan()
        p_boot_plan = mock.patch(
            "subiquity.server.controllers.storage.boot.get_boot_device_plan",
            return_value=boot_plan,
        )
        with p_max_primaries, p_boot_plan:
            scenarios = self.ctrler.available_use_gap_scenarios(install_min)

        self.assertEqual(expected_scenario, scenarios != [])

    @parameterized.expand(
        (
            (True, True),
            (False, False),
        )
    )
    async def test_available_use_gap_scenarios__core_boot(
        self, flag_enabled: bool, expected_core_boot_encrypted: bool
    ):
        await self.setup_core_boot_use_gap()
        install_min = self.ctrler.calculate_suggested_install_min()
        self.app.opts.experimental_use_gap_tpm_fde = flag_enabled
        scenarios = self.ctrler.available_use_gap_scenarios(install_min)
        self.assertEqual(
            expected_core_boot_encrypted,
            any(
                GuidedCapability.CORE_BOOT_ENCRYPTED in s[1].allowed for s in scenarios
            ),
        )

    async def test_available_erase_install_scenarios(self):
        await self._setup(FirmwareType.NONE, "gpt", fix_bios=True)
        install_min = self.ctrler.calculate_suggested_install_min()

        p1 = make_partition(self.model, self.disk, preserve=True, size=4 << 20)
        p2 = make_partition(self.model, self.disk, preserve=True, size=4 << 20)

        self.model._probe_data["os"] = {
            p1._path(): {
                "label": "Ubuntu",
                "long": "Ubuntu 22.04.1 LTS",
                "type": "linux",
                "version": "22.04.1",
            },
            p2._path(): {
                "label": "Ubuntu",
                "long": "Ubuntu 20.04.7 LTS",
                "type": "linux",
                "version": "20.04.7",
            },
        }

        scenario1, scenario2 = self.ctrler.available_erase_install_scenarios(
            install_min
        )

        # available_*_scenarios returns a list of tuple having an int as an index
        scenario1 = scenario1[1]
        scenario2 = scenario2[1]

        self.assertIsInstance(scenario1, GuidedStorageTargetEraseInstall)
        self.assertEqual(self.disk.id, scenario1.disk_id)
        self.assertEqual(p1.number, scenario1.partition_number)
        self.assertIsInstance(scenario2, GuidedStorageTargetEraseInstall)
        self.assertEqual(self.disk.id, scenario2.disk_id)
        self.assertEqual(p2.number, scenario2.partition_number)

    async def test_available_erase_install_scenarios__no_os(self):
        await self._setup(FirmwareType.NONE, "gpt", fix_bios=True)
        install_min = self.ctrler.calculate_suggested_install_min()

        make_partition(self.model, self.disk, preserve=True, size=4 << 20)
        make_partition(self.model, self.disk, preserve=True, size=4 << 20)

        self.assertFalse(self.ctrler.available_erase_install_scenarios(install_min))

    async def test_available_erase_install_scenarios__full_primaries(self):
        await self._setup(FirmwareType.UEFI, "dos", fix_bios=True)
        install_min = self.ctrler.calculate_suggested_install_min()

        p1 = make_partition(self.model, self.disk, preserve=True, size=4 << 20)
        p2 = make_partition(self.model, self.disk, preserve=True, size=4 << 20)
        make_partition(self.model, self.disk, preserve=True, size=4 << 20)
        make_partition(self.model, self.disk, preserve=True, size=4 << 20)

        self.model._probe_data["os"] = {
            p1._path(): {
                "label": "Ubuntu",
                "long": "Ubuntu 22.04.1 LTS",
                "type": "linux",
                "version": "22.04.1",
            },
            p2._path(): {
                "label": "Ubuntu",
                "long": "Ubuntu 20.04.7 LTS",
                "type": "linux",
                "version": "20.04.7",
            },
        }

        self.assertFalse(self.ctrler.available_erase_install_scenarios(install_min))

    async def test_available_erase_install_scenarios__with_logical_partitions(self):
        await self._setup(FirmwareType.UEFI, "dos", fix_bios=True)
        install_min = self.ctrler.calculate_suggested_install_min()

        model, disk = self.model, self.disk
        # Sizes are irrelevant
        size = 4 << 20

        # This is inspired from threebuntu-on-msdos.json
        p1 = make_partition(model, disk, preserve=True, size=size)
        make_partition(model, disk, preserve=True, size=size * 4, flag="extended")
        make_partition(model, disk, preserve=True, size=size)  # This is the ESP
        p5 = make_partition(model, disk, preserve=True, size=size, flag="logical")
        p6 = make_partition(model, disk, preserve=True, size=size, flag="logical")

        self.model._probe_data["os"] = {
            p1._path(): {
                "label": "Ubuntu",
                "long": "Ubuntu 20.04.4 LTS",
                "type": "linux",
                "version": "20.04.4",
            },
            p5._path(): {
                "label": "Ubuntu1",
                "long": "Ubuntu 21.10",
                "type": "linux",
                "version": "21.10",
            },
            p6._path(): {
                "label": "Ubuntu2",
                "long": "Ubuntu 22.04 LTS",
                "type": "linux",
                "version": "22.04",
            },
        }

        indexed_scenarios = self.ctrler.available_erase_install_scenarios(install_min)

        scenarios = [indexed_scenario[1] for indexed_scenario in indexed_scenarios]
        sorted_scenarios = sorted(
            scenarios, key=lambda sc: (sc.disk_id, sc.partition_number)
        )
        self.assertEqual(1, sorted_scenarios[0].partition_number)
        self.assertEqual(5, sorted_scenarios[1].partition_number)
        self.assertEqual(6, sorted_scenarios[2].partition_number)
        self.assertEqual(3, len(sorted_scenarios))

    async def test_resize_has_enough_room_for_partitions__one_primary(self):
        await self._setup(FirmwareType.NONE, "gpt", fix_bios=True)

        p = make_partition(self.model, self.disk, preserve=True, size=4 << 20)

        self.assertTrue(self.ctrler.resize_has_enough_room_for_partitions(self.disk, p))

    async def test_resize_has_enough_room_for_partitions__full_primaries(self):
        await self._setup(FirmwareType.NONE, "dos", fix_bios=True)

        p1 = make_partition(self.model, self.disk, preserve=True, size=4 << 20)
        p2 = make_partition(self.model, self.disk, preserve=True, size=4 << 20)
        p3 = make_partition(self.model, self.disk, preserve=True, size=4 << 20)
        p4 = make_partition(self.model, self.disk, preserve=True, size=4 << 20)

        self.assertFalse(
            self.ctrler.resize_has_enough_room_for_partitions(self.disk, p1)
        )
        self.assertFalse(
            self.ctrler.resize_has_enough_room_for_partitions(self.disk, p2)
        )
        self.assertFalse(
            self.ctrler.resize_has_enough_room_for_partitions(self.disk, p3)
        )
        self.assertFalse(
            self.ctrler.resize_has_enough_room_for_partitions(self.disk, p4)
        )

    @mock.patch("subiquity.server.controllers.storage.boot.get_boot_device_plan")
    async def test_resize_has_enough_room_for_partitions__one_more(self, p_boot_plan):
        await self._setup(FirmwareType.NONE, "dos", fix_bios=True)

        model = self.model
        disk = self.disk
        # Sizes are irrelevant
        size = 4 << 20
        p1 = make_partition(model, disk, preserve=True, size=size)
        p2 = make_partition(model, disk, preserve=True, size=size)
        p3 = make_partition(model, disk, preserve=True, size=size)

        p_boot_plan.return_value = boot.CreatePartPlan(
            mock.Mock(), mock.Mock(), mock.Mock()
        )
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p1))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p2))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p3))

        p_boot_plan.return_value = boot.NoOpBootPlan()
        self.assertTrue(self.ctrler.resize_has_enough_room_for_partitions(disk, p1))
        self.assertTrue(self.ctrler.resize_has_enough_room_for_partitions(disk, p2))
        self.assertTrue(self.ctrler.resize_has_enough_room_for_partitions(disk, p3))

    @mock.patch("subiquity.server.controllers.storage.boot.get_boot_device_plan")
    async def test_resize_has_enough_room_for_partitions__logical(self, p_boot_plan):
        await self._setup(FirmwareType.NONE, "dos", fix_bios=True)

        model = self.model
        disk = self.disk
        # Sizes are irrelevant
        size = 4 << 20
        p1 = make_partition(model, disk, preserve=True, size=size)
        p2 = make_partition(model, disk, preserve=True, size=size * 2, flag="extended")
        p5 = make_partition(model, disk, preserve=True, size=size, flag="logical")
        p6 = make_partition(model, disk, preserve=True, size=size, flag="logical")
        p3 = make_partition(model, disk, preserve=True, size=size)
        p4 = make_partition(model, disk, preserve=True, size=size)

        p_boot_plan.return_value = boot.CreatePartPlan(
            mock.Mock(), mock.Mock(), mock.Mock()
        )
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p1))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p2))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p3))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p4))
        # we're installing in a logical partition, but we still have not enough
        # room to apply the boot plan.
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p5))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p6))

        p_boot_plan.return_value = boot.NoOpBootPlan()
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p1))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p2))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p3))
        self.assertFalse(self.ctrler.resize_has_enough_room_for_partitions(disk, p4))
        # if we're installing in a logical partition, we have enough room
        self.assertTrue(self.ctrler.resize_has_enough_room_for_partitions(disk, p5))
        self.assertTrue(self.ctrler.resize_has_enough_room_for_partitions(disk, p6))

    async def test_guided_use_gap_core_boot_flag_disabled(self):
        choice = await self.setup_core_boot_use_gap()
        self.app.opts.experimental_use_gap_tpm_fde = False
        with self.assertRaises(AssertionError):
            await self.ctrler.guided(choice)

    async def test_guided_use_gap_core_boot_flag_enabled(self):
        choice = await self.setup_core_boot_use_gap()
        self.app.opts.experimental_use_gap_tpm_fde = True
        with mock.patch.object(self.ctrler, "guided_core_boot", return_value=None):
            await self.ctrler.guided(choice)
            self.ctrler.guided_core_boot.assert_called_once_with(self.disk, choice)


class TestManualBoot(IsolatedAsyncioTestCase):
    def _setup(self, firmware_type, ptable, **kw):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = firmware_type.value
        self.ctrler = StorageController(app=self.app)
        self.ctrler.calculate_suggested_install_min = mock.Mock()
        self.ctrler.calculate_suggested_install_min.return_value = 10 << 30
        self.ctrler.model = self.model = make_model(firmware_type)
        self.model.storage_version = 2
        self.ctrler._probe_task.task = mock.Mock()
        self.ctrler._probe_firmware_task.task = mock.Mock()
        self.ctrler._examine_systems_task.task = mock.Mock()
        self.ctrler._examined_source_count = self.ctrler._source_configured_count

    @parameterized.expand(firmware_types_and_ptables)
    async def test_get_boot_disks_only(self, firmware_type, ptable):
        self._setup(firmware_type, ptable)
        make_disk(self.model)
        resp = await self.ctrler.v2_GET()
        [d] = resp.disks
        self.assertTrue(d.can_be_boot_device)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_get_boot_disks_all(self, firmware_type, ptable):
        self._setup(firmware_type, ptable)
        make_disk(self.model)
        make_disk(self.model)
        resp = await self.ctrler.v2_GET()
        [d1, d2] = resp.disks
        self.assertTrue(d1.can_be_boot_device)
        self.assertTrue(d2.can_be_boot_device)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_get_boot_disks_some(self, firmware_type, ptable):
        self._setup(firmware_type, ptable)
        ctrler = make_nvme_controller(
            model=self.model, transport="tcp", tcp_addr="172.16.82.78", tcp_port=4420
        )

        d1 = make_disk(self.model)
        d2 = make_disk(self.model)
        make_disk(self.model, nvme_controller=ctrler)
        make_partition(self.model, d1, size=gaps.largest_gap_size(d1), preserve=True)
        if firmware_type == FirmwareType.NONE:
            # NONE will always pass the boot check, even on a full disk
            # .. well unless if it is a "remote" disk.
            bootable = set([d1.id, d2.id])
        else:
            bootable = set([d2.id])
        resp = await self.ctrler.v2_GET()
        for d in resp.disks:
            self.assertEqual(d.id in bootable, d.can_be_boot_device)

    @parameterized.expand(firmware_types_and_ptables)
    async def test_get_boot_disks_no_remote(self, firmware_type, ptable):
        self._setup(firmware_type, ptable)
        d = make_disk(self.model)
        with mock.patch.object(d, "on_remote_storage", return_value=False):
            resp = await self.ctrler.v2_GET()
        self.assertTrue(resp.disks[0].can_be_boot_device)
        with mock.patch.object(d, "on_remote_storage", return_value=True):
            resp = await self.ctrler.v2_GET()
        self.assertFalse(resp.disks[0].can_be_boot_device)


class TestCoreBootInstallMethods(IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.command_runner = mock.AsyncMock()
        self.app.opts.firmware_type = "UEFI"
        self.app.opts.block_probing_timeout = None
        self.app.prober = mock.Mock()
        self.app.prober.get_storage = mock.AsyncMock()
        self.app.prober.get_firmware = mock.AsyncMock(
            return_value={
                "bios-vendor": None,
                "bios-version": None,
                "bios-release-date": None,
            }
        )
        self.app.snapdapi = snapdapi.make_api_client(AsyncSnapd(get_fake_connection()))
        self.app.snapdinfo = mock.Mock(spec=SnapdInfo)
        self.app.dr_cfg = DRConfig()
        self.app.dr_cfg.systems_dir_exists = True
        self.app.controllers.Source.get_handler.return_value = TrivialSourceHandler("")
        self.app.base_model.source.search_drivers = False
        self.ctrler = StorageController(app=self.app)
        self.ctrler._configured = True
        self.ctrler.model = make_model(FirmwareType.UEFI)
        self.capability = GuidedCapability.CORE_BOOT_ENCRYPTED

        @contextlib.asynccontextmanager
        async def mounted(self, *, source_id):
            yield

        p = mock.patch(
            "subiquity.server.snapd.system_getter.SystemsDirMounter.mounted", mounted
        )
        p.start()
        self.addCleanup(p.stop)

    def _add_details_for_structures(self, structures):
        self.ctrler._info = VariationInfo(
            name="foo",
            label="system",
            system=snapdtypes.SystemDetails(
                label="system",
                volumes={
                    "pc": snapdtypes.Volume(
                        schema="gpt", structure=structures, bootloader="grub"
                    ),
                },
                model=snapdtypes.Model(
                    architecture="amd64",
                    snaps=[],
                ),
            ),
        )

    @parameterized.expand(
        (
            [{}, None],
            [
                {"password": "asdf"},
                VolumesAuth(
                    mode=VolumesAuthMode.PASSPHRASE, passphrase="asdf", pin=None
                ),
            ],
            [
                {"pin": "1234"},
                VolumesAuth(mode=VolumesAuthMode.PIN, passphrase=None, pin="1234"),
            ],
        )
    )
    async def test_guided_core_boot(self, va_input, va_expected):
        disk = make_disk(self.ctrler.model)
        arbitrary_uuid = str(uuid.uuid4())
        self._add_details_for_structures(
            [
                snapdtypes.VolumeStructure(
                    type="83,0FC63DAF-8483-4772-8E79-3D69D8477DE4",
                    offset=1 << 20,
                    size=1 << 30,
                    filesystem="ext4",
                    name="one",
                ),
                snapdtypes.VolumeStructure(
                    type=arbitrary_uuid, offset=2 << 30, size=1 << 30, filesystem="ext4"
                ),
            ]
        )
        choice = GuidedChoiceV2(
            target=GuidedStorageTargetReformat(
                disk_id=disk.id,
            ),
            capability=self.capability,
            **va_input,
        )
        await self.ctrler.guided_core_boot(disk, choice)
        if va_expected is None:
            self.assertIsNone(self.ctrler.core_boot_data.volumes_auth)
        else:
            self.assertEqual(va_expected, self.ctrler.core_boot_data.volumes_auth)
        [part1, part2] = disk.partitions()
        self.assertEqual(part1.offset, 1 << 20)
        self.assertEqual(part1.size, 1 << 30)
        self.assertEqual(part1.fs().fstype, "ext4")
        self.assertEqual(part1.flag, "linux")
        self.assertEqual(part1.partition_name, "one")
        self.assertEqual(part1.partition_type, GPT_LINUX_TYPE)
        self.assertEqual(part2.flag, None)
        self.assertEqual(part2.partition_type, arbitrary_uuid)

    async def test_guided_core_boot_no_preserve(self):
        """Existing partitions are never preserved for TPM/FDE reformat."""
        disk = make_disk(self.ctrler.model)
        # Add a partition at the same offset/size as the volume structure.
        old_part = make_partition(
            self.ctrler.model,
            disk,
            offset=1 << 20,
            size=1 << 30,
            preserve=True,
            flag="linux",
        )
        self._add_details_for_structures(
            [
                snapdtypes.VolumeStructure(
                    type=GPT_LINUX_TYPE,
                    offset=1 << 20,
                    size=1 << 30,
                    filesystem="ext4",
                ),
            ]
        )
        choice = GuidedChoiceV2(
            target=GuidedStorageTargetReformat(
                disk_id=disk.id,
            ),
            capability=self.capability,
        )
        await self.ctrler.guided_core_boot(disk, choice)
        self.assertIsNone(self.ctrler.core_boot_data.volumes_auth)
        [part] = disk.partitions()
        self.assertNotEqual(old_part, part)
        self.assertEqual(part.offset, 1 << 20)
        self.assertEqual(part.size, 1 << 30)
        self.assertEqual(part.flag, "linux")
        self.assertEqual(part.partition_type, GPT_LINUX_TYPE)
        self.assertFalse(part.preserve)
        self.assertEqual(part.fs().fstype, "ext4")

    async def test_guided_core_boot_system_data(self):
        disk = make_disk(self.ctrler.model)
        self._add_details_for_structures(
            [
                snapdtypes.VolumeStructure(
                    type="21686148-6449-6E6F-744E-656564454649",
                    offset=1 << 20,
                    name="BIOS Boot",
                    size=1 << 20,
                    role="",
                    filesystem="",
                ),
                snapdtypes.VolumeStructure(
                    type=GPT_LINUX_TYPE,
                    offset=2 << 20,
                    name="ptname",
                    size=2 << 30,
                    role=snapdtypes.Role.SYSTEM_DATA,
                    filesystem="ext4",
                ),
            ]
        )
        choice = GuidedChoiceV2(
            target=GuidedStorageTargetReformat(
                disk_id=disk.id,
            ),
            capability=self.capability,
        )
        await self.ctrler.guided_core_boot(disk, choice)
        self.assertIsNone(self.ctrler.core_boot_data.volumes_auth)
        [bios_part, part] = disk.partitions()
        self.assertEqual(part.offset, 2 << 20)
        self.assertEqual(part.partition_name, "ptname")
        self.assertEqual(part.flag, "linux")
        self.assertEqual(
            part.size, disk.size - (2 << 20) - disk.alignment_data().min_end_offset
        )
        self.assertEqual(part.fs().fstype, "ext4")
        self.assertEqual(part.fs().mount().path, "/")
        self.assertEqual(part.wipe, "superblock")

    async def test_from_sample_data(self):
        # calling this a unit test is definitely questionable. but it
        # runs much more quickly than the integration test!
        self.app.base_model.keyboard.setting.layout = "us"
        self.app.base_model.keyboard.setting.variant = ""
        self.app.base_model.keyboard.setting.toggle = None
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        disk = make_disk(model)
        self.app.base_model.source.current.type = "fsimage"
        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(
                path="", size=1, snapd_system_label="prefer-encrypted"
            ),
        }

        self.app.dr_cfg.systems_dir_exists = True

        await self.ctrler._examine_systems_task.start()
        self.ctrler.start()

        response = await self.ctrler.v2_guided_GET(wait=True)

        self.assertEqual(len(response.targets), 1)
        choice = GuidedChoiceV2(
            target=response.targets[0], capability=GuidedCapability.CORE_BOOT_ENCRYPTED
        )
        with mock.patch.object(self.ctrler, "configured") as m_configured:
            await self.ctrler.v2_guided_POST(choice)
        m_configured.assert_called_once()

        self.assertEqual(model.storage_version, 2)

        partition_count = len(
            [
                structure
                for structure in self.ctrler._info.system.volumes["pc"].structure
                if structure.role != snapdtypes.Role.MBR
            ]
        )
        self.assertEqual(partition_count, len(disk.partitions()))
        mounts = {m.path: m.device.volume for m in model._all(type="mount")}
        self.assertEqual(set(mounts.keys()), {"/", "/boot", "/boot/efi"})
        device_map = {p.id: random_string() for p in disk.partitions()}
        self.ctrler.update_devices(device_map)

        installer = CoreBootInstaller(self.app, self.ctrler.core_boot_data)

        with mock.patch.object(
            snapdapi, "post_and_wait", new_callable=mock.AsyncMock
        ) as mocked:
            mocked.return_value = snapdtypes.SystemActionResponseSetupEncryption(
                encrypted_devices={
                    snapdtypes.Role.SYSTEM_DATA: "enc-system-data",
                },
            )
            await installer.setup_encryption(
                context=self.ctrler.context,
                apply_encrypted_devices=self.ctrler.apply_encrypted_devices,
            )

        # setup_encryption mutates the filesystem model objects to
        # reference the newly created encrypted objects so re-read the
        # mount to device mapping.
        mounts = {m.path: m.device.volume for m in model._all(type="mount")}
        self.assertEqual(mounts["/"].path, "enc-system-data")

        with mock.patch.object(
            snapdapi, "post_and_wait", new_callable=mock.AsyncMock
        ) as mocked:
            await installer.finish_install(
                context=self.ctrler.context, kernel_components=[]
            )
        mocked.assert_called_once()
        [call] = mocked.mock_calls
        request = call.args[2]
        self.assertEqual(request.action, snapdtypes.SystemAction.INSTALL)
        self.assertEqual(request.step, snapdtypes.SystemActionStep.FINISH)

    async def test_from_sample_data_autoinstall(self):
        # calling this a unit test is definitely questionable. but it
        # runs much more quickly than the integration test!
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        disk = make_disk(model)
        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(
                path="", size=1, snapd_system_label="prefer-encrypted"
            ),
        }

        self.app.dr_cfg.systems_dir_exists = True

        await self.ctrler._examine_systems_task.start()
        await self.ctrler._examine_systems_task.wait()
        self.ctrler.start()

        await self.ctrler.run_autoinstall_guided({"name": "hybrid"})

        self.assertEqual(model.storage_version, 2)

        partition_count = len(
            [
                structure
                for structure in self.ctrler._info.system.volumes["pc"].structure
                if structure.role != snapdtypes.Role.MBR
            ]
        )
        self.assertEqual(partition_count, len(disk.partitions()))

    async def test_autoinstall_hybrid_use_gap_flag_disabled(self):
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        disk = make_disk(model)
        make_partition(model, disk, preserve=True, size=50 << 30)
        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(
                path="", size=1, snapd_system_label="prefer-encrypted"
            ),
        }
        self.app.dr_cfg.systems_dir_exists = True
        await self.ctrler._examine_systems_task.start()
        await self.ctrler._examine_systems_task.wait()
        self.ctrler.start()

        self.app.opts.experimental_use_gap_tpm_fde = False
        with self.assertRaises(AutoinstallError):
            await self.ctrler.run_autoinstall_guided(
                {
                    "name": "hybrid",
                    "mode": "use_gap",
                }
            )

    @parameterized.expand(
        (
            (True, True),
            (False, False),
        )
    )
    async def test_autoinstall_hybrid_use_gap(
        self, flag_enabled: bool, expect_ok: bool
    ):
        self.ctrler.model = model = make_model(FirmwareType.UEFI, storage_version=2)
        disk = make_disk(model, size=100 << 30)
        make_partition(model, disk, preserve=True, offset=50 << 30)
        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(
                path="", size=1, snapd_system_label="prefer-encrypted"
            ),
        }
        self.app.dr_cfg.systems_dir_exists = True
        await self.ctrler._examine_systems_task.start()
        await self.ctrler._examine_systems_task.wait()
        self.ctrler.start()

        self.app.opts.experimental_use_gap_tpm_fde = flag_enabled

        with mock.patch.object(self.ctrler, "guided") as m_guided:
            if expect_ok:
                m_guided_assertion = m_guided.assert_called_once
                context = contextlib.nullcontext()
            else:
                m_guided_assertion = m_guided.assert_not_called
                context = self.assertRaisesRegex(
                    AutoinstallError, "requires the --experimental-use-gap-tpm-fde flag"
                )

            with context:
                await self.ctrler.run_autoinstall_guided(
                    {
                        "name": "hybrid",
                        "mode": "use_gap",
                    }
                )
            m_guided_assertion()

    async def test_from_sample_data_defective(self):
        self.ctrler.model = model = make_model(FirmwareType.UEFI)
        make_disk(model)
        self.app.base_model.source.current.type = "fsimage"
        self.app.base_model.source.current.variations = {
            "default": CatalogEntryVariation(
                path="", size=1, snapd_system_label="defective"
            ),
        }
        self.app.dr_cfg.systems_dir_exists = True
        await self.ctrler._examine_systems_task.start()
        self.ctrler.start()
        response = await self.ctrler.v2_guided_GET(wait=True)
        self.assertEqual(len(response.targets), 1)
        self.assertEqual(len(response.targets[0].allowed), 0)
        self.assertEqual(len(response.targets[0].disallowed), 1)
        disallowed = response.targets[0].disallowed[0]
        self.assertEqual(
            disallowed.reason,
            GuidedDisallowedCapabilityReason.CORE_BOOT_ENCRYPTION_UNAVAILABLE,
        )


class TestMatchingDisks(IsolatedAsyncioTestCase):
    def setUp(self):
        firmware_type = FirmwareType.UEFI
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = firmware_type.value
        self.ctrler = StorageController(app=self.app)
        self.ctrler.model = make_model(firmware_type)

    def test_no_match_raises_AutoinstallError(self):
        with self.assertRaises(AutoinstallError):
            self.ctrler.get_bootable_matching_disk({"size": "largest"})
        with self.assertRaises(AutoinstallError):
            self.ctrler.get_bootable_matching_disks({"size": "largest"})

    def test_two_matches(self):
        d1 = make_disk(self.ctrler.model, size=10 << 30)
        d2 = make_disk(self.ctrler.model, size=20 << 30)
        self.assertEqual(
            d2, self.ctrler.get_bootable_matching_disk({"size": "largest"})
        )
        self.assertEqual(
            d1, self.ctrler.get_bootable_matching_disk({"size": "smallest"})
        )
        self.assertEqual(
            [d2, d1], self.ctrler.get_bootable_matching_disks({"size": "largest"})
        )
        self.assertEqual(
            [d1, d2], self.ctrler.get_bootable_matching_disks({"size": "smallest"})
        )

    @mock.patch("subiquity.common.storage.boot.can_be_boot_device")
    def test_actually_match_raid(self, m_cbb):
        r1 = make_raid(self.ctrler.model)
        m_cbb.return_value = True
        # a size based check will make the raid not largest because of 65MiB of
        # overhead
        actual = self.ctrler.get_bootable_matching_disk({"path": "/dev/md/*"})
        self.assertEqual(r1, actual)


class TestResetPartitionLookAhead(IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = None
        self.ctrler = StorageController(app=self.app)

    @parameterized.expand(
        # (config, is reset only)
        (
            ({}, False),
            (
                {
                    "storage": {},
                },
                False,
            ),
            (
                {
                    "storage": {
                        "layout": {
                            "name": "direct",
                            "reset-partition": True,
                        },
                    },
                },
                False,
            ),
            (
                {
                    "storage": {
                        "layout": {
                            "reset-partition-only": True,
                        },
                    },
                },
                True,
            ),
        )
    )
    def test_is_reset_partition_only_utility(self, config, expected):
        """Test is_reset_partition_only utility"""

        self.app.autoinstall_config = config

        self.assertEqual(self.ctrler.is_reset_partition_only(), expected)


class TestGuidedChoiceValidation(IsolatedAsyncioTestCase):
    def test_pin_and_pass(self):
        reformat = GuidedStorageTargetReformat(disk_id=mock.Mock())
        tpmfde = GuidedCapability.CORE_BOOT_ENCRYPTED
        choice = GuidedChoiceV2(
            target=reformat, capability=tpmfde, pin="01234", password="asdf"
        )
        with self.assertRaises(StorageInvalidUsageError):
            choice.validate()

    @parameterized.expand(
        (
            (GuidedCapability.MANUAL, False, False),
            (GuidedCapability.LVM_LUKS, False, True),
            (GuidedCapability.BTRFS_LUKS, False, True),
            (GuidedCapability.CORE_BOOT_ENCRYPTED, True, True),
            (GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED, True, True),
        )
    )
    def test_capability_pin_pass_validation(self, capability, pin_ok, pass_ok):
        def maybe_assert_raises(ok: bool):
            if ok:
                return contextlib.nullcontext()
            else:
                return self.assertRaises(StorageInvalidUsageError)

        reformat = GuidedStorageTargetReformat(disk_id=mock.Mock())
        choice = GuidedChoiceV2(target=reformat, capability=capability)
        pin_choice = attrs.evolve(choice, pin="01234")
        with maybe_assert_raises(pin_ok):
            pin_choice.validate()

        passphrase_choice = attrs.evolve(choice, password="asdf")
        with maybe_assert_raises(pass_ok):
            passphrase_choice.validate()


class TestCalculateEntropy(IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = make_app()
        self.app.controllers.Proxy = None
        self.app.opts.firmware_type = None
        self.ctrler = StorageController(app=self.app)
        self.ctrler._info = mock.Mock()
        self.ctrler._info.needs_systems_mount = False

    async def test_both_pin_and_pass(self):
        with self.assertRaises(StorageInvalidUsageError):
            await self.ctrler.v2_calculate_entropy_POST(
                CalculateEntropyRequest(passphrase="asdf", pin="01234")
            )

    async def test_neither_pin_and_pass(self):
        with self.assertRaises(StorageInvalidUsageError):
            await self.ctrler.v2_calculate_entropy_POST(CalculateEntropyRequest())

    @parameterized.expand(
        (
            ["asdf"],
            ["+1"],
            ["-1"],
        )
    )
    async def test_invalid_pin(self, pin):
        with self.assertRaises(StorageInvalidUsageError):
            await self.ctrler.v2_calculate_entropy_POST(
                CalculateEntropyRequest(pin=pin)
            )

    @parameterized.expand(
        (
            (
                "pin",
                "012",
                EntropyResponse(False, 3, 4, 5, failure_reasons=["low-entropy"]),
                "invalid-pin",
            ),
            (
                "passphrase",
                "asdf",
                EntropyResponse(False, 8, 8, 10, failure_reasons=["low-entropy"]),
                "invalid-passphrase",
            ),
        )
    )
    async def test_stub_invalid(self, type_, pin_or_pass, expected_entropy, kind):
        label = self.ctrler._info.label
        self.app.snapd = AsyncSnapd(get_fake_connection())

        with mock.patch.object(
            snapdapi, "make_api_client", return_value=self.app.snapdapi
        ):
            with mock.patch.object(
                self.app.snapdapi.v2.systems[label],
                "POST",
                new_callable=mock.AsyncMock,
                return_value=snapdtypes.EntropyCheckResponse(
                    kind=kind,
                    message="did not pass quality checks",
                    value=snapdtypes.InsufficientEntropyDetails(
                        reasons=[snapdtypes.InsufficientEntropyReasons.LOW_ENTROPY],
                        entropy_bits=expected_entropy.entropy_bits,
                        min_entropy_bits=expected_entropy.min_entropy_bits,
                        optimal_entropy_bits=expected_entropy.optimal_entropy_bits,
                    ),
                ),
            ):
                actual = await self.ctrler.v2_calculate_entropy_POST(
                    CalculateEntropyRequest(**{type_: pin_or_pass})
                )

        self.assertEqual(expected_entropy, actual)

    @parameterized.expand(
        (
            ("pin", "01234", EntropyResponse(True, 5, 4, 8)),
            ("passphrase", "asdfasdf", EntropyResponse(True, 8, 8, 16)),
        )
    )
    async def test_stub_valid(self, type_, pin_or_pass, expected_entropy):
        label = self.ctrler._info.label
        self.app.snapd = AsyncSnapd(get_fake_connection())

        with mock.patch.object(
            snapdapi, "make_api_client", return_value=self.app.snapdapi
        ):
            with mock.patch.object(
                self.app.snapdapi.v2.systems[label],
                "POST",
                new_callable=mock.AsyncMock,
                return_value=snapdtypes.EntropyCheckResponse(
                    entropy_bits=expected_entropy.entropy_bits,
                    min_entropy_bits=expected_entropy.min_entropy_bits,
                    optimal_entropy_bits=expected_entropy.optimal_entropy_bits,
                ),
            ):
                actual = await self.ctrler.v2_calculate_entropy_POST(
                    CalculateEntropyRequest(**{type_: pin_or_pass})
                )

        self.assertEqual(expected_entropy, actual)


class TestSystemsProbeOrdering(IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = make_app()
        self.app.opts.firmware_type = None
        self.probes = []

        class Proxy:
            _set_task = None

            @property
            def proxy_set_task(self):
                return self._set_task

        self.proxy = Proxy()
        self.app.controllers.Proxy = self.proxy
        self.ctrler = StorageController(self.app)

        async def examine():
            self.probes.append(self.ctrler._examine_for_restart)

        self.ctrler._examine_systems_task.func = examine

    async def _configure_source(self):
        await self.app.hub.abroadcast((InstallerChannels.CONFIGURED, "source"))

    async def test_desktop_probes_when_storage_uses_the_result(self):
        await self._configure_source()
        self.assertIsNone(self.ctrler._examine_systems_task.task)

        await self.ctrler._ensure_systems_probed()
        await self.ctrler._ensure_systems_probed()

        self.assertEqual([None], self.probes)

    async def test_source_change_reprobes_when_storage_uses_the_result(self):
        await self._configure_source()
        await self.ctrler._ensure_systems_probed()

        await self._configure_source()
        self.assertEqual([None], self.probes)

        await self.ctrler._ensure_systems_probed()
        await self.ctrler._ensure_systems_probed()

        self.assertEqual([None, None], self.probes)

    async def test_autoinstall_probes_once_after_proxy_restart(self):
        release = asyncio.Event()

        async def restart():
            await release.wait()

        self.proxy._set_task = asyncio.create_task(restart())
        await self._configure_source()
        self.assertIsNone(self.ctrler._examine_systems_task.task)

        ensured = asyncio.create_task(self.ctrler._ensure_systems_probed())
        await asyncio.sleep(0)
        self.assertFalse(ensured.done())
        self.assertEqual([], self.probes)

        release.set()
        await ensured
        await self.ctrler._ensure_systems_probed()

        self.assertEqual([self.proxy._set_task], self.probes)

    async def test_server_text_probes_once_after_proxy_restart(self):
        await self._configure_source()
        self.assertIsNone(self.ctrler._examine_systems_task.task)

        release = asyncio.Event()

        async def restart():
            await release.wait()

        self.proxy._set_task = asyncio.create_task(restart())
        ensured = asyncio.create_task(self.ctrler._ensure_systems_probed())
        await asyncio.sleep(0)
        self.assertFalse(ensured.done())
        self.assertEqual([], self.probes)

        release.set()
        await ensured

        self.assertEqual([self.proxy._set_task], self.probes)

    async def test_guided_get_waits_out_an_in_flight_restart(self):
        await self._configure_source()
        self.ctrler._probe_task = mock.Mock(done=mock.Mock(return_value=True))
        self.ctrler._probe_firmware_task = mock.Mock(done=mock.Mock(return_value=True))
        self.ctrler._errors = {}

        self.proxy._set_task = asyncio.create_task(self._hold_restart())
        status = await self.ctrler.v2_guided_GET()

        self.assertEqual(ProbeStatus.PROBING, status.status)
        self.assertEqual([], self.probes)
        self.proxy._set_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.proxy._set_task

    async def _hold_restart(self):
        await asyncio.Event().wait()
