# Copyright 2020 Canonical, Ltd.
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

import logging
from typing import Optional

from curtin.block import get_resize_fstypes

from subiquity.common.storage import boot, gaps
from subiquity.common.storage.errors import StorageInvalidUsageError
from subiquity.common.storage.spec import (
    FileSystemSpec,
    LogicalVolumeSpec,
    PartitionSpec,
    RaidSpec,
    VolGroupSpec,
)
from subiquity.common.types.storage import FirmwareType
from subiquity.models.storage import (
    LVM_CHUNK_SIZE,
    Filesystem,
    LVM_LogicalVolume,
    LVM_VolGroup,
    Partition,
    Raid,
    RecoveryKeyHandler,
    ZPool,
    align_up,
)
from subiquitycore.utils import write_named_tempfile

log = logging.getLogger("subiquity.common.storage.manipulator")

zfs_boot_features = [
    "async_destroy",
    "bookmarks",
    "embedded_data",
    "empty_bpobj",
    "enabled_txg",
    "extensible_dataset",
    "filesystem_limits",
    "hole_birth",
    "large_blocks",
    "lz4_compress",
    "spacemap_histogram",
]


class StorageManipulator:
    def create_mount(self, fs, spec: FileSystemSpec):
        if spec.get("mount") is None:
            return
        mount = self.model.add_mount(fs, spec["mount"], options=spec.get("options"))
        if self.model.needs_bootloader_partition():
            vol = fs.volume
            if vol.type == "partition" and boot.can_be_boot_device(vol.device):
                self.add_boot_disk(vol.device)
        return mount

    def delete_mount(self, mount):
        if mount is None:
            return
        self.model.remove_mount(mount)

    def create_mounted_subvolume(self, fs: Filesystem, name: str, spec: FileSystemSpec):
        """Create a subvolume on fs and mount it according to spec."""
        subvolume = self.model.add_subvolume(fs, name)
        self.create_mount(fs, spec)
        return subvolume

    def create_filesystem(self, volume, spec: FileSystemSpec):
        if spec.get("fstype") is None:
            # prep partitions are always wiped (and never have a filesystem)
            if getattr(volume, "flag", None) != "prep":
                volume.wipe = spec.get("wipe", volume.wipe)
            fstype = volume.original_fstype()
            if fstype is None:
                return None
        else:
            fstype = spec["fstype"]
            # partition editing routines are expected to provide the
            # appropriate wipe value.  partition additions may not, give them a
            # basic wipe value consistent with older behavior until we prove
            # that everyone does so correctly.
            volume.wipe = spec.get("wipe", "superblock")
        preserve = volume.wipe is None
        fs = self.model.add_filesystem(volume, fstype, preserve)
        if isinstance(volume, Partition):
            if fstype == "swap":
                volume.flag = "swap"
            elif volume.flag == "swap":
                volume.flag = ""
        if spec.get("fstype") == "swap":
            self.model.add_mount(fs, "")
        elif spec.get("fstype") is None and spec.get("use_swap"):
            self.model.add_mount(fs, "")
        else:
            self.create_mount(fs, spec)
        return fs

    def delete_filesystem(self, fs):
        if fs is None:
            return
        for sv in list(fs._subvolumes):
            self.model.remove_subvolume(sv)
        for mount in list(fs.mounts()):
            self.delete_mount(mount)
        self.model.remove_filesystem(fs)

    delete_format = delete_filesystem

    def create_partition(self, device, gap, spec: FileSystemSpec, **kw):
        flag = kw.pop("flag", None)
        if gap.in_extended:
            if flag not in (None, "logical"):
                log.debug(
                    f"overriding flag {flag} due to being in an extended partition"
                )
            flag = "logical"
        part = self.model.add_partition(
            device, size=gap.size, offset=gap.offset, flag=flag, **kw
        )
        self.create_filesystem(part, spec)
        return part

    def delete_partition(
        self,
        part,
        *,
        override_preserve=False,
        allow_renumbering=True,
        allow_moving=True,
    ):
        if (
            not override_preserve
            and part.device.preserve
            and self.model.storage_version < 2
        ):
            raise Exception("cannot delete partitions from preserved disks")
        self.clear(part)
        self.model.remove_partition(
            part, allow_renumbering=allow_renumbering, allow_moving=allow_moving
        )

    def create_raid(self, spec: RaidSpec):
        for d in spec["devices"] | spec["spare_devices"]:
            self.clear(d)
        raid = self.model.add_raid(
            spec["name"], spec["level"].value, spec["devices"], spec["spare_devices"]
        )
        return raid

    def delete_raid(self, raid: Raid | None):
        if raid is None:
            return
        self.clear(raid)
        for v in raid._subvolumes:
            self.delete_raid(v)
        for p in list(raid.partitions()):
            self.delete_partition(p, override_preserve=True)
        for d in set(raid.devices) | set(raid.spare_devices):
            d.wipe = "superblock"
        self.model.remove_raid(raid)

    def maybe_wrap_in_luks(
        self,
        device,
        *,
        passphrase: Optional[str] = None,
        recovery_key: Optional[RecoveryKeyHandler] = None,
    ):
        """Wrap the device in a LUKS device if a passphrase is supplied.

        Otherwise, return the device unchanged.
        """
        if passphrase:
            device = self.model.add_dm_crypt(
                device,
                key=passphrase,
                recovery_key=recovery_key,
            )
        return device

    def create_volgroup(self, spec: VolGroupSpec):
        devices = set()
        for device in spec["devices"]:
            self.clear(device)
            device = self.maybe_wrap_in_luks(
                device,
                passphrase=spec.get("passphrase"),
                recovery_key=spec.get("recovery-key"),
            )
            devices.add(device)
        return self.model.add_volgroup(name=spec["name"], devices=devices)

    create_lvm_volgroup = create_volgroup

    def delete_volgroup(self, vg: LVM_VolGroup):
        for lv in list(vg.partitions()):
            self.delete_logical_volume(lv)
        for d in vg.devices:
            d.wipe = "superblock"
            if d.type == "dm_crypt":
                self.model.remove_dm_crypt(d)
        self.model.remove_volgroup(vg)

    delete_lvm_volgroup = delete_volgroup

    def delete_zpool(self, zpool: ZPool):
        for zfs in list(zpool._zfses):
            self.model._remove(zfs)
        for d in zpool.vdevs:
            d.wipe = "superblock"
        self.model.remove_zpool(zpool)

    def create_logical_volume(self, vg: LVM_VolGroup, spec: LogicalVolumeSpec):
        lv = self.model.add_logical_volume(
            vg=vg, name=spec["name"], size=align_up(spec["size"], LVM_CHUNK_SIZE)
        )
        self.create_filesystem(lv, spec)
        return lv

    create_lvm_partition = create_logical_volume

    def delete_logical_volume(self, lv: LVM_LogicalVolume):
        self.clear(lv)
        self.model.remove_logical_volume(lv)

    delete_lvm_partition = delete_logical_volume

    cryptoswap_options = [
        "cipher=aes-cbc-essiv:sha256",
        "initramfs",
        "plain",
        "size=256",
        "swap",
    ]

    def create_cryptoswap(self, device):
        dmc = self.model.add_dm_crypt(
            device,
            keyfile="/dev/urandom",
            options=self.cryptoswap_options,
        )
        self.create_filesystem(dmc, dict(fstype="swap"))
        return dmc

    def create_zpool(
        self,
        device,
        pool,
        mountpoint,
        boot=False,
        canmount="on",
        encryption_style=None,
        key=None,
    ):
        fs_properties = dict(
            atime=None,
            acltype="posixacl",
            canmount=canmount,
            compression="lz4",
            devices="off",
            normalization="formD",
            relatime="on",
            sync="standard",
            xattr="sa",
        )

        keyfile = None
        if key is not None:
            keyfile = write_named_tempfile("zpool-key-", key)

        pool_properties = dict(ashift=12, autotrim="on", version=None)
        default_features = True
        if boot:
            default_features = False
            for feat in zfs_boot_features:
                pool_properties[f"feature@{feat}"] = "enabled"
        else:
            fs_properties["dnodesize"] = "auto"

        return self.model.add_zpool(
            device,
            pool,
            mountpoint,
            default_features=default_features,
            fs_properties=fs_properties,
            pool_properties=pool_properties,
            encryption_style=encryption_style,
            keyfile=keyfile,
        )

    def delete(self, obj):
        if obj is None:
            return
        getattr(self, "delete_" + obj.type)(obj)

    def clear(self, obj, wipe=None):
        if obj.type == "disk":
            obj.preserve = False
        if wipe is None:
            wipe = "superblock"
        obj.wipe = wipe
        for subobj in obj.fs(), obj.constructed_device():
            self.delete(subobj)

    def reformat(self, disk, ptable: Optional[str], wipe=None):
        """Reformat the specified disk. If ptable is None, use the default
        partition table type."""
        disk.grub_device = False
        for p in list(disk.partitions()):
            self.delete_partition(
                p, override_preserve=True, allow_renumbering=False, allow_moving=False
            )
        disk.ptable = ptable
        self.clear(disk, wipe)

    def can_resize_partition(self, partition, *, wipe=None):
        # For a new partition.
        if not partition.preserve:
            return True
        # For an existing partition that is being wiped.
        if wipe is not None:
            return True
        if partition.format not in get_resize_fstypes():
            return False
        return True

    def _edit_keeps_subvolume_layout(self, volume, spec) -> bool:
        """A volume with subvolumes or multiple mounts may only be resized/renamed.

        volume is the partition or logical volume being edited.  Rebuilding
        its filesystem from the single spec["mount"] would discard subvolumes
        or additional mounts.  Changing the format or wipe goes through
        delete/reformat instead.  Raises before anything is modified if the
        edit asks for more than a resize or rename.
        """
        fs = volume.fs()
        if fs is None:
            return False
        if not fs._subvolumes and len(fs.mounts()) <= 1:
            return False
        if "fstype" in spec and spec["fstype"] != fs.fstype:
            raise StorageInvalidUsageError(
                "cannot change format of a filesystem with subvolumes "
                "or multiple mounts"
            )
        if spec.get("wipe") not in (None, volume.wipe):
            raise StorageInvalidUsageError(
                "cannot change wipe of a filesystem with subvolumes "
                "or multiple mounts"
            )
        # A present "mount" key is a request (None means unmount); only the
        # value reported for this volume counts as unchanged.
        if "mount" in spec and spec["mount"] != volume.primary_mount_path:
            raise StorageInvalidUsageError(
                "cannot change mounts of a filesystem with subvolumes "
                "or multiple mounts"
            )
        return True

    def partition_disk_handler(
        self, disk, spec: PartitionSpec, *, partition=None, gap=None
    ):
        log.debug("partition_disk_handler: %s %s %s %s", disk, spec, partition, gap)

        if partition is not None:
            keep_layout = self._edit_keeps_subvolume_layout(partition, spec)
            if "size" in spec and spec["size"] != partition.size:
                trailing, gap_size = gaps.movable_trailing_partitions_and_gap_size(
                    partition
                )
                new_size = align_up(spec["size"])
                size_change = new_size - partition.size
                if size_change > gap_size:
                    raise Exception("partition size too large")
                if not self.can_resize_partition(partition, wipe=spec.get("wipe")):
                    raise Exception("partition cannot support resize")
                partition.size = new_size
                partition.resize = True
                for part in trailing:
                    part.offset += size_change
            if keep_layout:
                # Only the size changed; keep the filesystem, its
                # subvolumes and all of their mounts.
                return
            self.delete_filesystem(partition.fs())
            self.create_filesystem(partition, spec)
            return

        if len(disk.partitions()) == 0:
            if disk.type == "disk":
                disk.preserve = False
                disk.wipe = "superblock-recursive"
            elif disk.type == "raid":
                disk.wipe = "superblock-recursive"

        needs_boot = self.model.needs_bootloader_partition()
        log.debug("model needs a bootloader partition? {}".format(needs_boot))
        can_be_boot = boot.can_be_boot_device(disk)
        if needs_boot and len(disk.partitions()) == 0 and can_be_boot:
            self.add_boot_disk(disk)

            # adjust downward the partition size (if necessary) to accommodate
            # bios/grub partition.  It's OK and useful to assign a new gap:
            # 1) with len(partitions()) == 0 there could only have been 1 gap
            # 2) having just done add_boot_disk(), the gap is no longer valid.
            gap = gaps.largest_gap(disk)
            if spec["size"] > gap.size:
                log.debug(
                    "Adjusting request down from %s to %s", spec["size"], gap.size
                )
                spec["size"] = gap.size

        gap = gap.split(spec["size"])[0]
        self.create_partition(disk, gap, spec)

        log.debug("Successfully added partition")

    def logical_volume_handler(self, vg, spec: LogicalVolumeSpec, *, partition, gap):
        # keep the partition name for compat with PartitionStretchy.handler
        lv = partition

        log.debug("logical_volume_handler: %s %s %s", vg, lv, spec)

        if lv is not None:
            keep_layout = self._edit_keeps_subvolume_layout(lv, spec)
            if "name" in spec:
                lv.name = spec["name"]
            if "size" in spec:
                new_size = align_up(spec["size"], LVM_CHUNK_SIZE)
                size_change = new_size - lv.size
                if size_change > gaps.largest_gap_size(vg):
                    raise Exception("lv size too large")
                lv.size = new_size
            if keep_layout:
                # Only the name or size changed; keep the filesystem, its
                # subvolumes and all of their mounts.
                return
            self.delete_filesystem(lv.fs())
            self.create_filesystem(lv, spec)
            return

        self.create_logical_volume(vg, spec)

    def add_format_handler(self, volume, spec: FileSystemSpec):
        log.debug("add_format_handler %s %s", volume, spec)
        self.clear(volume)
        self.create_filesystem(volume, spec)

    def raid_handler(self, existing, spec: RaidSpec):
        log.debug("raid_handler %s %s", existing, spec)
        if existing is not None:
            for d in existing.devices | existing.spare_devices:
                d._constructed_device = None
            for d in spec["devices"] | spec["spare_devices"]:
                self.clear(d)
                d._constructed_device = existing
            existing.name = spec["name"]
            existing.raidlevel = spec["level"].value
            existing.devices = spec["devices"]
            existing.spare_devices = spec["spare_devices"]
        else:
            self.create_raid(spec)

    def volgroup_handler(self, existing: LVM_VolGroup | None, spec: VolGroupSpec):
        if existing is not None:
            for d in existing.devices:
                if d.type == "dm_crypt":
                    self.model.remove_dm_crypt(d)
                    d = d.volume
                d._constructed_device = None
            devices = set()
            for d in spec["devices"]:
                self.clear(d)
                d = self.maybe_wrap_in_luks(
                    d,
                    passphrase=spec.get("passphrase"),
                    recovery_key=spec.get("recovery-key"),
                )
                d._constructed_device = existing
                devices.add(d)
            existing.name = spec["name"]
            existing.devices = devices
        else:
            self.create_volgroup(spec)

    def _mount_esp(self, part):
        if part.fs() is None:
            self.model.add_filesystem(part, "fat32")
        self.model.add_mount(part.fs(), "/boot/efi")

    def remove_boot_disk(self, boot_disk):
        if self.model.firmware_type == FirmwareType.BIOS:
            boot_disk.grub_device = False
        partitions = [
            p for p in boot_disk.partitions() if boot.is_bootloader_partition(p)
        ]
        remount = False
        if boot_disk.preserve:
            if self.model.firmware_type == FirmwareType.BIOS:
                return
            for p in partitions:
                p.grub_device = False
                if self.model.firmware_type == FirmwareType.PREP:
                    p.wipe = None
                elif self.model.firmware_type == FirmwareType.UEFI:
                    if p.fs():
                        if p.fs().is_mounted():
                            for mount in list(p.fs().mounts()):
                                self.delete_mount(mount)
                            remount = True
                        if not p.fs().preserve and p.original_fstype():
                            self.delete_filesystem(p.fs())
                            self.model.add_filesystem(
                                p, p.original_fstype(), preserve=True
                            )
        else:
            full = gaps.largest_gap_size(boot_disk) == 0
            tot_size = 0
            for p in partitions:
                tot_size += p.size
                if p.fs() and p.fs().is_mounted():
                    remount = True
                self.delete_partition(p)
            if full:
                largest_part = max(boot_disk.partitions(), key=lambda p: p.size)
                largest_part.size += tot_size
        if self.model.firmware_type == FirmwareType.UEFI and remount:
            part = self.model._one(type="partition", grub_device=True)
            if part:
                self._mount_esp(part)

    def add_boot_disk(self, new_boot_disk):
        if not self.supports_resilient_boot:
            for disk in boot.all_boot_devices(self.model):
                self.remove_boot_disk(disk)
        plan = boot.get_boot_device_plan(new_boot_disk)
        if plan is None:
            raise ValueError(f"No known plan to make {new_boot_disk} bootable")
        plan.apply(self)
        if not new_boot_disk._has_preexisting_partition():
            if new_boot_disk.type == "disk":
                new_boot_disk.preserve = False
