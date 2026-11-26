# Copyright 2019 Canonical, Ltd.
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

import contextlib
import pathlib
import unittest
from unittest import mock

import attr

from subiquity.common.storage import boot, gaps, sizes
from subiquity.common.storage.actions import DeviceAction
from subiquity.common.storage.manipulator import StorageManipulator
from subiquity.common.storage.spec import FileSystemSpec
from subiquity.models.storage import FirmwareType, MiB, Partition, RecoveryKeyHandler
from subiquity.models.tests.test_storage import (
    make_disk,
    make_filesystem,
    make_lv,
    make_model,
    make_partition,
    make_vg,
)
from subiquitycore.tests.parameterized import parameterized


def make_manipulator(firmware_type=None, storage_version=1):
    manipulator = StorageManipulator()
    manipulator.model = make_model(firmware_type)
    manipulator.model.storage_version = storage_version
    manipulator.supports_resilient_boot = True
    return manipulator


def make_manipulator_and_disk(firmware_type=None):
    manipulator = make_manipulator(firmware_type)
    return manipulator, make_disk(manipulator.model)


@attr.s(auto_attribs=True)
class MoveResize:
    part: Partition
    offset: int
    size: int


def Move(part, offset):
    return MoveResize(part, offset, 0)


def Resize(part, size):
    return MoveResize(part, 0, size)


def Unchanged(part):
    return MoveResize(part, 0, 0)


@attr.s(auto_attribs=True)
class Create:
    offset: int
    size: int


class TestStorageManipulator(unittest.TestCase):
    def test_delete_encrypted_vg(self):
        manipulator, disk = make_manipulator_and_disk()
        spec = {
            "passphrase": "passw0rd",
            "devices": {disk},
            "name": "vg0",
        }
        vg = manipulator.create_volgroup(spec)
        manipulator.delete_volgroup(vg)
        dm_crypts = [a for a in manipulator.model._actions if a.type == "dm_crypt"]
        self.assertEqual(dm_crypts, [])

    def test_maybe_wrap_in_luks(self):
        manipulator, disk = make_manipulator_and_disk()
        device = manipulator.maybe_wrap_in_luks(disk, passphrase="passw0rd")
        self.assertEqual(device.type, "dm_crypt")
        self.assertEqual(device.key, "passw0rd")
        self.assertEqual(device.volume, disk)
        self.assertIsNone(device.recovery_key)

    def test_maybe_wrap_in_luks_recovery_key(self):
        manipulator, disk = make_manipulator_and_disk()
        recovery_key = RecoveryKeyHandler(
            live_location=pathlib.Path("/run/recovery-key.txt"),
            backup_location=pathlib.Path("/var/log/installer/recovery-key.txt"),
        )
        device = manipulator.maybe_wrap_in_luks(
            disk, passphrase="passw0rd", recovery_key=recovery_key
        )
        self.assertEqual(device.recovery_key, recovery_key)

    def test_maybe_wrap_in_luks_no_passphrase(self):
        manipulator, disk = make_manipulator_and_disk()
        device = manipulator.maybe_wrap_in_luks(disk)
        self.assertEqual(device, disk)
        dm_crypts = [a for a in manipulator.model._actions if a.type == "dm_crypt"]
        self.assertEqual(dm_crypts, [])

    def test_delete_zpool(self):
        manipulator, disk = make_manipulator_and_disk()
        zpool = manipulator.model.add_zpool(device=disk, pool="pool0", mountpoint="/")
        manipulator.delete_zpool(zpool)
        self.assertNotIn(zpool, manipulator.model._actions)
        self.assertEqual(disk.wipe, "superblock")

    def test_delete_zpool_with_zfses(self):
        manipulator, disk = make_manipulator_and_disk()
        zpool = manipulator.model.add_zpool(device=disk, pool="pool0", mountpoint="/")
        zfs = zpool.create_zfs(volume="pool0/ROOT")
        manipulator.delete_zpool(zpool)
        self.assertNotIn(zpool, manipulator.model._actions)
        self.assertNotIn(zfs, manipulator.model._actions)
        self.assertEqual(disk.wipe, "superblock")

    def test_wipe_existing_fs(self):
        # LP: #1983036 - edit a partition to wipe it and mount it, but not
        # actually change the fs type already there
        # example: it's ext2, wipe and make it ext2 again
        manipulator, d = make_manipulator_and_disk()
        p = make_partition(manipulator.model, d, preserve=True)
        fs = make_filesystem(
            manipulator.model, partition=p, fstype="ext2", preserve=True
        )
        manipulator.delete_filesystem(fs)
        spec = {"wipe": "random"}
        with mock.patch.object(p, "original_fstype") as original_fstype:
            original_fstype.return_value = "ext2"
            fs = manipulator.create_filesystem(p, spec)
        self.assertTrue(p.preserve)
        self.assertEqual("random", p.wipe)
        self.assertFalse(fs.preserve)
        self.assertEqual("ext2", fs.fstype)

    def test_create_mounted_subvolume(self):
        manipulator, disk = make_manipulator_and_disk()
        p = make_partition(manipulator.model, disk)
        fs = make_filesystem(manipulator.model, partition=p, fstype="btrfs")
        sv = manipulator.create_mounted_subvolume(
            fs, "@", FileSystemSpec(mount="/", options="subvol=@")
        )
        self.assertEqual("@", sv.name)
        self.assertIs(fs, sv.volume)
        self.assertIn(sv, manipulator.model._actions)
        mount = manipulator.model._one(type="mount")
        self.assertEqual("/", mount.path)
        self.assertEqual("subvol=@", mount.options)
        self.assertEqual([mount], fs.mounts())

    def test_delete_mounted_subvolumes(self):
        manipulator, disk = make_manipulator_and_disk()
        p = make_partition(manipulator.model, disk)
        fs = make_filesystem(manipulator.model, partition=p, fstype="btrfs")
        root_sv = manipulator.create_mounted_subvolume(
            fs, "@", FileSystemSpec(mount="/", options="subvol=@")
        )
        home_sv = manipulator.create_mounted_subvolume(
            fs, "@home", FileSystemSpec(mount="/home", options="subvol=@home")
        )
        root_mount = manipulator.model._one(type="mount", path="/")
        home_mount = manipulator.model._one(type="mount", path="/home")
        manipulator.delete_filesystem(fs)
        self.assertNotIn(fs, manipulator.model._actions, "filesystem")
        self.assertNotIn(root_sv, manipulator.model._actions, "root subvolume")
        self.assertNotIn(home_sv, manipulator.model._actions, "home subvolume")
        self.assertNotIn(root_mount, manipulator.model._actions, "root mount")
        self.assertNotIn(home_mount, manipulator.model._actions, "home mount")

    def _btrfs_with_subvolumes(self):
        manipulator, disk = make_manipulator_and_disk()
        p = make_partition(manipulator.model, disk, size=disk.size // 2)
        fs = make_filesystem(manipulator.model, partition=p, fstype="btrfs")
        # same order as guided_btrfs: @home before @
        manipulator.create_mounted_subvolume(
            fs, "@home", FileSystemSpec(mount="/home", options="subvol=@home")
        )
        manipulator.create_mounted_subvolume(
            fs, "@", FileSystemSpec(mount="/", options="subvol=@")
        )
        return manipulator, disk, p, fs

    def test_subvolume_mounts_all_tracked(self):
        _, _, p, fs = self._btrfs_with_subvolumes()
        self.assertEqual({"/", "/home"}, {m.path for m in fs.mounts()})
        self.assertEqual(["/", "/home"], p.mount_paths)

    @parameterized.expand((("/",), ("/home",)))
    def test_unmount_one_subvolume_keeps_fs_mounted(self, path):
        manipulator, _, p, fs = self._btrfs_with_subvolumes()
        manipulator.delete_mount(manipulator.model._one(type="mount", path=path))
        self.assertTrue(fs.is_mounted())
        self.assertFalse(fs._available())
        self.assertEqual(1, len(fs.mounts()))
        self.assertNotIn(path, p.mount_paths)

    def test_resize_keeps_subvolume_layout(self):
        manipulator, disk, p, fs = self._btrfs_with_subvolumes()
        before = {(m.path, m.options) for m in fs.mounts()}
        new_size = p.size + (1 << 30)
        manipulator.partition_disk_handler(disk, {"size": new_size}, partition=p)
        self.assertEqual(new_size, p.size)
        self.assertIs(fs, p.fs())
        self.assertEqual(before, {(m.path, m.options) for m in fs.mounts()})
        self.assertEqual(["@", "@home"], sorted(sv.name for sv in fs._subvolumes))

    @parameterized.expand(
        (
            ({"fstype": "ext4"}, "format"),
            ({"mount": "/srv"}, "mounts"),
            ({"mount": None}, "mounts"),
            ({"wipe": "zero"}, "wipe"),
        )
    )
    def test_edit_subvolume_fs_rejects_rebuild(self, spec, what):
        manipulator, disk, p, fs = self._btrfs_with_subvolumes()
        trailing = make_partition(manipulator.model, disk, size=disk.size // 4)
        size, offset = p.size, trailing.offset
        # a resize request alongside the forbidden change must not be applied
        spec = {**spec, "size": p.size + (1 << 30)}
        with self.assertRaisesRegex(Exception, what):
            manipulator.partition_disk_handler(disk, spec, partition=p)
        self.assertEqual(size, p.size)
        self.assertFalse(p.resize)
        self.assertEqual(offset, trailing.offset)
        self.assertEqual(2, len(fs._subvolumes))
        self.assertEqual(2, len(fs.mounts()))

    def test_edit_subvolume_fs_accepts_unchanged_mount(self):
        manipulator, disk, p, fs = self._btrfs_with_subvolumes()
        new_size = p.size + (1 << 30)
        manipulator.partition_disk_handler(
            disk, {"size": new_size, "mount": "/"}, partition=p
        )
        self.assertEqual(new_size, p.size)
        self.assertEqual(["/", "/home"], p.mount_paths)
        self.assertEqual(2, len(fs._subvolumes))

    def test_can_only_add_boot_once(self):
        # This is really testing model code but it's much easier to test with a
        # manipulator around.
        for fwt in FirmwareType:
            manipulator, disk = make_manipulator_and_disk(fwt)
            if DeviceAction.TOGGLE_BOOT not in DeviceAction.supported(disk):
                continue
            manipulator.add_boot_disk(disk)
            self.assertFalse(
                DeviceAction.TOGGLE_BOOT.can(disk)[0],
                "add_boot_disk(disk) did not make _can_TOGGLE_BOOT false "
                "with firmware type {}".format(fwt),
            )

    def assertIsMountedAtBootEFI(self, device):
        efi_mnts = device._m._all(type="mount", path="/boot/efi")
        self.assertEqual(len(efi_mnts), 1)
        self.assertEqual(efi_mnts[0].device.volume, device)

    def assertNotMounted(self, device):
        if device.fs():
            self.assertEqual(device.fs().mounts(), [])

    def add_existing_boot_partition(self, manipulator, disk):
        if manipulator.model.firmware_type == FirmwareType.BIOS:
            part = manipulator.model.add_partition(
                disk, size=1 << 20, offset=0, flag="bios_grub"
            )
        elif manipulator.model.firmware_type == FirmwareType.UEFI:
            part = manipulator.model.add_partition(
                disk, size=512 << 20, offset=0, flag="boot"
            )
        elif manipulator.model.firmware_type == FirmwareType.PREP:
            part = manipulator.model.add_partition(
                disk, size=8 << 20, offset=0, flag="prep"
            )
        part.preserve = True
        return part

    def assertIsBootDisk(self, manipulator, disk):
        if manipulator.model.firmware_type == FirmwareType.BIOS:
            self.assertTrue(disk.grub_device)
            if disk.ptable == "gpt":
                self.assertEqual(disk.partitions()[0].flag, "bios_grub")
        elif manipulator.model.firmware_type == FirmwareType.UEFI:
            for part in disk.partitions():
                if part.flag == "boot" and part.grub_device:
                    return
            self.fail("{} is not a boot disk".format(disk))
        elif manipulator.model.firmware_type == FirmwareType.PREP:
            for part in disk.partitions():
                if part.flag == "prep" and part.grub_device:
                    self.assertEqual(part.wipe, "zero")
                    return
            self.fail("{} is not a boot disk".format(disk))

    def assertIsNotBootDisk(self, manipulator, disk):
        if manipulator.model.firmware_type == FirmwareType.BIOS:
            self.assertFalse(disk.grub_device)
        elif manipulator.model.firmware_type == FirmwareType.UEFI:
            for part in disk.partitions():
                if part.flag == "boot" and part.grub_device:
                    self.fail("{} is a boot disk".format(disk))
        elif manipulator.model.firmware_type == FirmwareType.PREP:
            for part in disk.partitions():
                if part.flag == "prep" and part.grub_device:
                    self.fail("{} is a boot disk".format(disk))

    def test_boot_disk_resilient(self):
        for fwt in FirmwareType:
            if fwt == FirmwareType.NONE:
                continue
            manipulator = make_manipulator(fwt)
            manipulator.supports_resilient_boot = True

            disk1 = make_disk(manipulator.model, preserve=False)
            disk2 = make_disk(manipulator.model, preserve=False)
            gap = gaps.largest_gap(disk2)
            disk2p1 = manipulator.model.add_partition(
                disk2, size=gap.size, offset=gap.offset
            )

            manipulator.add_boot_disk(disk1)
            self.assertIsBootDisk(manipulator, disk1)
            if fwt == FirmwareType.UEFI:
                self.assertIsMountedAtBootEFI(disk1.partitions()[0])

            size_before = disk2p1.size
            manipulator.add_boot_disk(disk2)
            self.assertIsBootDisk(manipulator, disk1)
            self.assertIsBootDisk(manipulator, disk2)
            if fwt == FirmwareType.UEFI:
                self.assertIsMountedAtBootEFI(disk1.partitions()[0])
                self.assertNotMounted(disk2.partitions()[0])
            self.assertEqual(len(disk2.partitions()), 2)
            self.assertEqual(disk2.partitions()[1], disk2p1)
            self.assertEqual(disk2.partitions()[0].size + disk2p1.size, size_before)

            manipulator.remove_boot_disk(disk1)
            self.assertIsNotBootDisk(manipulator, disk1)
            self.assertIsBootDisk(manipulator, disk2)
            if fwt == FirmwareType.UEFI:
                self.assertIsMountedAtBootEFI(disk2.partitions()[0])
            self.assertEqual(len(disk1.partitions()), 0)

            manipulator.remove_boot_disk(disk2)
            self.assertIsNotBootDisk(manipulator, disk2)
            self.assertEqual(len(disk2.partitions()), 1)
            self.assertEqual(disk2p1.size, size_before)

    def test_boot_disk_no_resilient(self):
        for fwt in FirmwareType:
            if fwt == FirmwareType.NONE:
                continue
            manipulator = make_manipulator(fwt)
            manipulator.supports_resilient_boot = False

            disk1 = make_disk(manipulator.model, preserve=False)
            disk2 = make_disk(manipulator.model, preserve=False)
            gap = gaps.largest_gap(disk2)
            disk2p1 = manipulator.model.add_partition(
                disk2, size=gap.size, offset=gap.offset
            )

            manipulator.add_boot_disk(disk1)
            self.assertIsBootDisk(manipulator, disk1)
            if fwt == FirmwareType.UEFI:
                self.assertIsMountedAtBootEFI(disk1.partitions()[0])

            size_before = disk2p1.size
            manipulator.add_boot_disk(disk2)
            self.assertIsNotBootDisk(manipulator, disk1)
            self.assertIsBootDisk(manipulator, disk2)
            if fwt == FirmwareType.UEFI:
                self.assertIsMountedAtBootEFI(disk2.partitions()[0])
            self.assertEqual(len(disk2.partitions()), 2)
            self.assertEqual(disk2.partitions()[1], disk2p1)
            self.assertEqual(disk2.partitions()[0].size + disk2p1.size, size_before)

    def test_boot_disk_existing(self):
        for fwt in FirmwareType:
            if fwt == FirmwareType.NONE:
                continue
            manipulator = make_manipulator(fwt)

            disk1 = make_disk(manipulator.model, preserve=True)
            part = self.add_existing_boot_partition(manipulator, disk1)

            wipe_before = part.wipe
            manipulator.add_boot_disk(disk1)
            self.assertIsBootDisk(manipulator, disk1)
            if fwt == FirmwareType.UEFI:
                self.assertIsMountedAtBootEFI(part)

            manipulator.remove_boot_disk(disk1)
            self.assertIsNotBootDisk(manipulator, disk1)
            self.assertEqual(len(disk1.partitions()), 1)
            self.assertEqual(part.wipe, wipe_before)
            if fwt == FirmwareType.UEFI:
                self.assertNotMounted(part)

    def test_mounting_partition_makes_boot_disk(self):
        manipulator = make_manipulator(FirmwareType.UEFI)
        disk1 = make_disk(manipulator.model, preserve=True)
        disk1p1 = manipulator.model.add_partition(
            disk1, size=512 << 20, offset=0, flag="boot"
        )
        disk1p1.preserve = True
        disk1p2 = manipulator.model.add_partition(
            disk1, size=8192 << 20, offset=513 << 20
        )
        disk1p2.preserve = True
        manipulator.partition_disk_handler(
            disk1, {"fstype": "ext4", "mount": "/"}, partition=disk1p2
        )
        efi_mnt = manipulator.model._mount_for_path("/boot/efi")
        self.assertEqual(efi_mnt.device.volume, disk1p1)

    def test_add_boot_has_valid_offset(self):
        for fwt in FirmwareType:
            if fwt == FirmwareType.NONE:
                continue
            manipulator = make_manipulator(fwt)

            disk1 = make_disk(manipulator.model, preserve=True)
            manipulator.add_boot_disk(disk1)
            part = gaps.parts_and_gaps(disk1)[0]
            self.assertEqual(1024 * 1024, part.offset)

    @contextlib.contextmanager
    def assertPartitionOperations(self, disk, *ops):
        existing_parts = set(disk.partitions())
        part_details = {}

        for op in ops:
            if isinstance(op, MoveResize):
                part_details[op.part] = (
                    op.part.offset + op.offset,
                    op.part.size + op.size,
                )

        try:
            yield
        finally:
            new_parts = set(disk.partitions())
            created_parts = new_parts - existing_parts
            try:
                for op in ops:
                    if isinstance(op, MoveResize):
                        new_parts.remove(op.part)
                        self.assertEqual(
                            part_details[op.part], (op.part.offset, op.part.size)
                        )
                    else:
                        for part in created_parts:
                            lhs = (part.offset, part.size)
                            rhs = (op.offset, op.size)
                            if lhs == rhs:
                                created_parts.remove(part)
                                new_parts.remove(part)
                                break
                        else:
                            self.fail("did not find new partition")
            except AssertionError as exc:
                self.fail("Failure checking {}:\n{}".format(op, exc))
            if new_parts:
                self.fail("no assertion about {}".format(new_parts))

    @parameterized.expand([(1,), (2,)])
    def test_add_boot_BIOS_empty(self, version):
        manipulator = make_manipulator(FirmwareType.BIOS, version)
        disk = make_disk(manipulator.model, preserve=True)
        with self.assertPartitionOperations(
            disk,
            Create(
                offset=disk.alignment_data().min_start_offset,
                size=sizes.BIOS_GRUB_SIZE_BYTES,
            ),
        ):
            manipulator.add_boot_disk(disk)

        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand([(1,), (2,)])
    def test_add_boot_BIOS_full(self, version):
        manipulator = make_manipulator(FirmwareType.BIOS, version)
        disk = make_disk(manipulator.model, preserve=True)
        part = make_partition(manipulator.model, disk, size=gaps.largest_gap_size(disk))

        with self.assertPartitionOperations(
            disk,
            Create(
                offset=disk.alignment_data().min_start_offset,
                size=sizes.BIOS_GRUB_SIZE_BYTES,
            ),
            MoveResize(
                part=part,
                offset=sizes.BIOS_GRUB_SIZE_BYTES,
                size=-sizes.BIOS_GRUB_SIZE_BYTES,
            ),
        ):
            manipulator.add_boot_disk(disk)

        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand([(1,), (2,)])
    def test_add_boot_BIOS_half_full(self, version):
        manipulator = make_manipulator(FirmwareType.BIOS, version)
        disk = make_disk(manipulator.model, preserve=True)
        part = make_partition(
            manipulator.model, disk, size=gaps.largest_gap_size(disk) // 2
        )
        with self.assertPartitionOperations(
            disk,
            Create(
                offset=disk.alignment_data().min_start_offset,
                size=sizes.BIOS_GRUB_SIZE_BYTES,
            ),
            Move(part=part, offset=sizes.BIOS_GRUB_SIZE_BYTES),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand([(1,), (2,)])
    def test_add_boot_BIOS_full_resizes_larger(self, version):
        manipulator = make_manipulator(FirmwareType.BIOS)
        # 2002MiB so that the space available for partitioning (2000MiB)
        # divided by 4 is an whole number of megabytes.
        disk = make_disk(manipulator.model, preserve=True, size=2002 * MiB)
        part_smaller = make_partition(
            manipulator.model, disk, size=gaps.largest_gap_size(disk) // 4
        )
        part_larger = make_partition(
            manipulator.model, disk, size=gaps.largest_gap_size(disk)
        )
        with self.assertPartitionOperations(
            disk,
            Create(
                offset=disk.alignment_data().min_start_offset,
                size=sizes.BIOS_GRUB_SIZE_BYTES,
            ),
            Move(part=part_smaller, offset=sizes.BIOS_GRUB_SIZE_BYTES),
            MoveResize(
                part=part_larger,
                offset=sizes.BIOS_GRUB_SIZE_BYTES,
                size=-sizes.BIOS_GRUB_SIZE_BYTES,
            ),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand([(1,), (2,)])
    def test_no_add_boot_BIOS_preserved_full(self, version):
        manipulator = make_manipulator(FirmwareType.BIOS, version)
        disk = make_disk(manipulator.model, preserve=True)
        full_size = gaps.largest_gap_size(disk)
        make_partition(manipulator.model, disk, size=full_size, preserve=True)
        self.assertFalse(boot.can_be_boot_device(disk))

    def test_no_add_boot_BIOS_preserved_v1(self):
        manipulator = make_manipulator(FirmwareType.BIOS, 1)
        disk = make_disk(manipulator.model, preserve=True)
        half_size = gaps.largest_gap_size(disk) // 2
        make_partition(
            manipulator.model, disk, size=half_size, offset=half_size, preserve=True
        )
        self.assertFalse(boot.can_be_boot_device(disk))

    def test_add_boot_BIOS_preserved_v2(self):
        manipulator = make_manipulator(FirmwareType.BIOS, 2)
        disk = make_disk(manipulator.model, preserve=True)
        half_size = gaps.largest_gap_size(disk) // 2
        part = make_partition(
            manipulator.model, disk, size=half_size, offset=half_size, preserve=True
        )
        with self.assertPartitionOperations(
            disk,
            Create(
                offset=disk.alignment_data().min_start_offset,
                size=sizes.BIOS_GRUB_SIZE_BYTES,
            ),
            Unchanged(part=part),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    def test_add_boot_BIOS_new_and_preserved_v2(self):
        manipulator = make_manipulator(FirmwareType.BIOS, 2)
        # 2002MiB so that the space available for partitioning (2000MiB)
        # divided by 4 is an whole number of megabytes.
        disk = make_disk(manipulator.model, preserve=True, size=2002 * MiB)
        avail = gaps.largest_gap_size(disk)
        p1_new = make_partition(manipulator.model, disk, size=avail // 4)
        p2_preserved = make_partition(
            manipulator.model, disk, size=3 * avail // 4, preserve=True
        )
        with self.assertPartitionOperations(
            disk,
            Create(
                offset=disk.alignment_data().min_start_offset,
                size=sizes.BIOS_GRUB_SIZE_BYTES,
            ),
            MoveResize(
                part=p1_new,
                offset=sizes.BIOS_GRUB_SIZE_BYTES,
                size=-sizes.BIOS_GRUB_SIZE_BYTES,
            ),
            Unchanged(part=p2_preserved),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand([(1,), (2,)])
    def test_no_add_boot_BIOS_preserved_at_start(self, version):
        manipulator = make_manipulator(FirmwareType.BIOS, version)
        disk = make_disk(manipulator.model, preserve=True)
        half_size = gaps.largest_gap_size(disk) // 2
        make_partition(manipulator.model, disk, size=half_size, preserve=True)
        self.assertFalse(boot.can_be_boot_device(disk))

    @parameterized.expand([(1,), (2,)])
    def test_no_add_boot_BIOS_gpt_teeny_disk(self, version):
        # Showed up in VM testing - the ISO created cloud-localds shows up as a
        # potential install target, and weird things happen.
        manipulator = make_manipulator(FirmwareType.BIOS, version)
        disk = make_disk(manipulator.model, ptable="gpt", size=1 << 20)
        self.assertFalse(boot.can_be_boot_device(disk))

    @parameterized.expand([(1,), (2,)])
    def test_add_boot_BIOS_msdos(self, version):
        manipulator = make_manipulator(FirmwareType.BIOS, version)
        disk = make_disk(manipulator.model, preserve=True, ptable="msdos")
        part = make_partition(
            manipulator.model, disk, size=gaps.largest_gap_size(disk), preserve=True
        )
        with self.assertPartitionOperations(
            disk,
            Unchanged(part=part),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    def boot_size_for_disk(self, disk):
        fwt = disk._m.firmware_type
        if fwt == FirmwareType.UEFI:
            return sizes.get_efi_size(disk.size)
        elif fwt == FirmwareType.PREP:
            return sizes.PREP_GRUB_SIZE_BYTES
        else:
            self.fail("unexpected firmware type %r" % (fwt,))

    ADD_BOOT_PARAMS = [
        (FirmwareType.UEFI, 1),
        (FirmwareType.PREP, 1),
        (FirmwareType.UEFI, 2),
        (FirmwareType.PREP, 2),
    ]

    @parameterized.expand(ADD_BOOT_PARAMS)
    def test_add_boot_empty(self, fwt, version):
        manipulator = make_manipulator(fwt, version)
        disk = make_disk(manipulator.model, preserve=True)
        with self.assertPartitionOperations(
            disk,
            Create(
                offset=disk.alignment_data().min_start_offset,
                size=self.boot_size_for_disk(disk),
            ),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand(ADD_BOOT_PARAMS)
    def test_add_boot_full(self, fwt, version):
        manipulator = make_manipulator(fwt, version)
        disk = make_disk(manipulator.model, preserve=True)
        part = make_partition(manipulator.model, disk, size=gaps.largest_gap_size(disk))
        size = self.boot_size_for_disk(disk)
        with self.assertPartitionOperations(
            disk,
            Create(offset=disk.alignment_data().min_start_offset, size=size),
            MoveResize(part=part, offset=size, size=-size),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand(ADD_BOOT_PARAMS)
    def test_add_boot_half_full(self, fwt, version):
        manipulator = make_manipulator(fwt, version)
        disk = make_disk(manipulator.model, preserve=True)
        part = make_partition(
            manipulator.model, disk, size=gaps.largest_gap_size(disk) // 2
        )
        size = self.boot_size_for_disk(disk)
        with self.assertPartitionOperations(
            disk,
            Unchanged(part=part),
            Create(offset=part.offset + part.size, size=size),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand(ADD_BOOT_PARAMS)
    def test_add_boot_full_resizes_larger(self, fwt, version):
        manipulator = make_manipulator(fwt, version)
        # 2002MiB so that the space available for partitioning (2000MiB)
        # divided by 4 is an whole number of megabytes.
        disk = make_disk(manipulator.model, preserve=True, size=2002 * MiB)
        part_smaller = make_partition(
            manipulator.model, disk, size=gaps.largest_gap_size(disk) // 4
        )
        part_larger = make_partition(
            manipulator.model, disk, size=gaps.largest_gap_size(disk)
        )
        size = self.boot_size_for_disk(disk)
        with self.assertPartitionOperations(
            disk,
            Unchanged(part_smaller),
            Create(offset=part_smaller.offset + part_smaller.size, size=size),
            MoveResize(part=part_larger, offset=size, size=-size),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand(ADD_BOOT_PARAMS)
    def test_no_add_boot_full_preserved_partition(self, fwt, version):
        manipulator = make_manipulator(fwt, version)
        disk = make_disk(manipulator.model, preserve=True)
        full_size = gaps.largest_gap_size(disk)
        make_partition(manipulator.model, disk, size=full_size, preserve=True)
        self.assertFalse(boot.can_be_boot_device(disk))

    @parameterized.expand(ADD_BOOT_PARAMS)
    def test_add_boot_half_preserved_partition(self, fwt, version):
        manipulator = make_manipulator(fwt, version)
        disk = make_disk(manipulator.model, preserve=True)
        half_size = gaps.largest_gap_size(disk) // 2
        part = make_partition(manipulator.model, disk, size=half_size, preserve=True)
        size = self.boot_size_for_disk(disk)
        if version == 1:
            self.assertFalse(boot.can_be_boot_device(disk))
        else:
            with self.assertPartitionOperations(
                disk,
                Unchanged(part),
                Create(offset=part.offset + part.size, size=size),
            ):
                manipulator.add_boot_disk(disk)
            self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand([(FirmwareType.UEFI,), (FirmwareType.PREP,)])
    def test_add_boot_half_preserved_half_new_partition(self, fwt):
        # This test is v2 only because you can only get into this
        # situation in a v2 world.
        manipulator = make_manipulator(fwt, 2)
        disk = make_disk(manipulator.model, preserve=True)
        half_size = gaps.largest_gap_size(disk) // 2
        old_part = make_partition(manipulator.model, disk, size=half_size)
        new_part = make_partition(manipulator.model, disk, size=half_size)
        old_part.preserve = True
        size = self.boot_size_for_disk(disk)
        with self.assertPartitionOperations(
            disk,
            Unchanged(old_part),
            Create(offset=new_part.offset, size=size),
            MoveResize(part=new_part, offset=size, size=-size),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    @parameterized.expand(ADD_BOOT_PARAMS)
    def test_add_boot_existing_boot_partition(self, fwt, version):
        manipulator = make_manipulator(fwt, version)
        disk = make_disk(manipulator.model, preserve=True, size=2002 * MiB)
        if fwt == FirmwareType.UEFI:
            flag = "boot"
        else:
            flag = "prep"
        boot_part = make_partition(
            manipulator.model, disk, size=self.boot_size_for_disk(disk), flag=flag
        )
        rest_part = make_partition(manipulator.model, disk)
        boot_part.preserve = rest_part.preserve = True
        with self.assertPartitionOperations(
            disk,
            Unchanged(boot_part),
            Unchanged(rest_part),
        ):
            manipulator.add_boot_disk(disk)
        self.assertIsBootDisk(manipulator, disk)

    def test_logical_no_esp_in_gap(self):
        manipulator = make_manipulator(FirmwareType.UEFI, storage_version=2)
        m = manipulator.model
        d1 = make_disk(m, preserve=True, ptable="msdos")
        size = gaps.largest_gap_size(d1)
        make_partition(m, d1, flag="extended", preserve=True, size=size)
        size = gaps.largest_gap_size(d1) // 2
        make_partition(m, d1, flag="logical", preserve=True, size=size)
        self.assertTrue(gaps.largest_gap_size(d1) > sizes.uefi_scale.maximum)
        self.assertFalse(boot.can_be_boot_device(d1))

    def test_logical_no_esp_by_resize(self):
        manipulator = make_manipulator(FirmwareType.UEFI, storage_version=2)
        m = manipulator.model
        d1 = make_disk(m, preserve=True, ptable="msdos")
        size = gaps.largest_gap_size(d1)
        make_partition(m, d1, flag="extended", preserve=True, size=size)
        size = gaps.largest_gap_size(d1)
        p5 = make_partition(m, d1, flag="logical", preserve=True, size=size)
        self.assertFalse(boot.can_be_boot_device(d1, resize_partition=p5))

    def test_logical_no_esp_in_new_part(self):
        manipulator = make_manipulator(FirmwareType.UEFI, storage_version=2)
        m = manipulator.model
        d1 = make_disk(m, preserve=True, ptable="msdos")
        size = gaps.largest_gap_size(d1)
        make_partition(m, d1, flag="extended", size=size)
        size = gaps.largest_gap_size(d1)
        make_partition(m, d1, flag="logical", size=size)
        self.assertFalse(boot.can_be_boot_device(d1))

    @parameterized.expand([[FirmwareType.UEFI], [FirmwareType.PREP]])
    def test_too_many_primaries(self, fwt):
        manipulator = make_manipulator(fwt, storage_version=2)
        m = manipulator.model
        d1 = make_disk(m, preserve=True, ptable="msdos", size=100 << 30)
        tenth = 10 << 30
        for i in range(4):
            make_partition(m, d1, preserve=True, size=tenth)
        gap = gaps.largest_gap(d1)
        self.assertTrue(gap.size > sizes.uefi_scale.maximum)
        self.assertFalse(gap.is_usable)
        self.assertFalse(boot.can_be_boot_device(d1))

    def test_logical_when_in_extended(self):
        manipulator = make_manipulator(storage_version=2)
        m = manipulator.model
        d1 = make_disk(m, preserve=True, ptable="msdos")
        size = gaps.largest_gap_size(d1)
        make_partition(m, d1, flag="extended", size=size)
        gap = gaps.largest_gap(d1)
        p = manipulator.create_partition(d1, gap, spec={}, flag="primary")
        self.assertEqual(p.flag, "logical")


class TestReformat(unittest.TestCase):
    def setUp(self):
        self.manipulator = make_manipulator()

    def test_reformat_default(self):
        disk = make_disk(self.manipulator.model, ptable=None)
        self.manipulator.reformat(disk, ptable=None)
        self.assertEqual(None, disk.ptable)

    def test_reformat_to_gpt(self):
        disk = make_disk(self.manipulator.model, ptable=None)
        self.manipulator.reformat(disk, "gpt")
        self.assertEqual("gpt", disk.ptable)

    def test_reformat_to_msdos(self):
        disk = make_disk(self.manipulator.model, ptable=None)
        self.manipulator.reformat(disk, "msdos")
        self.assertEqual("msdos", disk.ptable)

    def test_reformat_with_partitions(self):
        """We had a bug earlier where the ptable parameter of reformat would be
        essentially ignored when the disk to reformat had partitions.  Ensure
        this isn't the case anymore.
        """
        disk = make_disk(self.manipulator.model, ptable="gpt")
        make_partition(self.manipulator.model, disk)
        self.manipulator.reformat(disk, "msdos")
        self.assertEqual("msdos", disk.ptable)

    def test_reformat_unsupported_disk(self):
        # Start with a GPT disk so we can call make_partition, but then reset
        # it to unsupported.
        disk = make_disk(self.manipulator.model, ptable="gpt")
        make_partition(self.manipulator.model, disk)

        disk.ptable = "unsupported"

        self.manipulator.reformat(disk, ptable=None)


class TestCanResize(unittest.TestCase):
    def setUp(self):
        self.manipulator = make_manipulator()

    def test_resize_unpreserved(self):
        disk = make_disk(self.manipulator.model, ptable=None)
        part = make_partition(self.manipulator.model, disk, preserve=False)
        self.assertTrue(self.manipulator.can_resize_partition(part))

    def test_resize_ext4(self):
        disk = make_disk(self.manipulator.model, ptable=None)
        part = make_partition(self.manipulator.model, disk, preserve=True)
        make_filesystem(self.manipulator.model, partition=part, fstype="ext4")
        self.assertTrue(self.manipulator.can_resize_partition(part))

    def test_resize_invalid(self):
        disk = make_disk(self.manipulator.model, ptable=None)
        part = make_partition(self.manipulator.model, disk, preserve=True)
        make_filesystem(self.manipulator.model, partition=part, fstype="asdf")
        self.assertFalse(self.manipulator.can_resize_partition(part))

    def test_resize_invalid_but_wipe(self):
        disk = make_disk(self.manipulator.model, ptable=None)
        part = make_partition(self.manipulator.model, disk, preserve=True)
        make_filesystem(self.manipulator.model, partition=part, fstype="asdf")
        self.assertTrue(self.manipulator.can_resize_partition(part, wipe="superblock"))


class TestLogicalVolumeResize(unittest.TestCase):
    # LP: #2166333
    def setUp(self):
        self.manipulator = make_manipulator()

    def _make_vg_with_half_lv(self):
        disk = make_disk(self.manipulator.model)
        vg = make_vg(self.manipulator.model, [disk])
        half = gaps.align_down(gaps.largest_gap_size(vg) // 2, gaps.LVM_CHUNK_SIZE)
        lv = make_lv(self.manipulator.model, vg=vg, size=half)
        make_filesystem(self.manipulator.model, partition=lv, fstype="ext4")
        return vg, lv

    def test_resize_lv_to_max_allowed(self):
        vg, lv = self._make_vg_with_half_lv()
        free = gaps.largest_gap_size(vg)
        max_size = lv.size + free
        self.manipulator.logical_volume_handler(
            vg,
            {"size": max_size, "fstype": "ext4"},
            partition=lv,
            gap=None,
        )
        self.assertEqual(lv.size, max_size)

    def test_resize_lv_too_large(self):
        vg, lv = self._make_vg_with_half_lv()
        free = gaps.largest_gap_size(vg)
        with self.assertRaisesRegex(Exception, "lv size too large"):
            self.manipulator.logical_volume_handler(
                vg,
                {"size": lv.size + free + gaps.LVM_CHUNK_SIZE, "fstype": "ext4"},
                partition=lv,
                gap=None,
            )

    def _make_vg_with_btrfs_lv(self):
        disk = make_disk(self.manipulator.model)
        vg = make_vg(self.manipulator.model, [disk])
        half = gaps.align_down(gaps.largest_gap_size(vg) // 2, gaps.LVM_CHUNK_SIZE)
        lv = make_lv(self.manipulator.model, vg=vg, size=half)
        fs = make_filesystem(self.manipulator.model, partition=lv, fstype="btrfs")
        for name, path in (("@home", "/home"), ("@", "/")):
            self.manipulator.create_mounted_subvolume(
                fs, name, FileSystemSpec(mount=path, options=f"subvol={name}")
            )
        return vg, lv, fs

    def test_resize_lv_keeps_subvolume_layout(self):
        vg, lv, fs = self._make_vg_with_btrfs_lv()
        before = {(m.path, m.options) for m in fs.mounts()}
        new_size = lv.size + gaps.LVM_CHUNK_SIZE
        self.manipulator.logical_volume_handler(
            vg, {"size": new_size, "name": "renamed"}, partition=lv, gap=None
        )
        self.assertEqual(new_size, lv.size)
        self.assertEqual("renamed", lv.name)
        self.assertIs(fs, lv.fs())
        self.assertEqual(before, {(m.path, m.options) for m in fs.mounts()})
        self.assertEqual(["@", "@home"], sorted(sv.name for sv in fs._subvolumes))

    @parameterized.expand(
        (
            ({"fstype": "ext4"}, "format"),
            ({"mount": "/srv"}, "mounts"),
            ({"mount": None}, "mounts"),
            ({"wipe": "zero"}, "wipe"),
        )
    )
    def test_edit_lv_with_subvolumes_rejects_rebuild(self, spec, what):
        vg, lv, fs = self._make_vg_with_btrfs_lv()
        name, size = lv.name, lv.size
        # a rename and resize alongside the forbidden change must not apply
        spec = {**spec, "name": "renamed", "size": lv.size + gaps.LVM_CHUNK_SIZE}
        with self.assertRaisesRegex(Exception, what):
            self.manipulator.logical_volume_handler(vg, spec, partition=lv, gap=None)
        self.assertEqual(name, lv.name)
        self.assertEqual(size, lv.size)
        self.assertEqual(2, len(fs._subvolumes))
        self.assertEqual(2, len(fs.mounts()))
