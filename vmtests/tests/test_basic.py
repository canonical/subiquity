import pytest

from . import Firmware, GiB, MiB, assert_install_error


def test_bios_direct(vmm):
    # please keep this test simple, it's meant to be an introduction to the
    # concept.
    cc = """
      autoinstall:
        storage:
          layout:
            name: direct
    """

    sut = vmm.install(
        firmware=Firmware.BIOS,
        disk_sizes_GiB=[10],
        cloud_config=cc,
    )

    [vda] = sut.lsblk()["blockdevices"]
    [vda1, vda2] = vda["children"]
    assert vda1["size"] == MiB
    assert vda2["size"] == 10 * GiB - 3 * MiB


def test_uefi_direct(vmm):
    # the UEFI layout adds an ESP (mounted at /boot/efi) ahead of the root
    # partition.  For a 10 GiB disk the ESP is sized to its minimum of
    # 538 MiB, leaving the rest for root.
    cc = """
      autoinstall:
        storage:
          layout:
            name: direct
    """

    sut = vmm.install(
        firmware=Firmware.UEFI,
        disk_sizes_GiB=[10],
        cloud_config=cc,
    )

    [vda] = sut.lsblk()["blockdevices"]
    [vda1, vda2] = vda["children"]
    assert vda1["size"] == 538 * MiB
    assert vda2["size"] == 10 * GiB - 540 * MiB


def test_uefi_lvm(vmm):
    # the UEFI guided LVM layout produces three partitions: an ESP at
    # /boot/efi, a /boot partition, and a PV that backs an LVM volume group
    # with a single logical volume mounted at /.  For a 10 GiB disk the ESP is
    # sized to its minimum (538 MiB) and /boot to its minimum (1792 MiB), with
    # the remainder forming the PV.
    cc = """
      autoinstall:
        storage:
          layout:
            name: lvm
    """

    sut = vmm.install(
        firmware=Firmware.UEFI,
        disk_sizes_GiB=[10],
        cloud_config=cc,
    )

    [vda] = sut.lsblk()["blockdevices"]
    [vda1, vda2, vda3] = vda["children"]
    assert vda1["size"] == 538 * MiB
    assert vda2["size"] == 1792 * MiB
    assert vda3["size"] == 10 * GiB - 540 * MiB - 1792 * MiB

    # the PV (vda3) is consumed by the volume group; lsblk nests the logical
    # volume under it.
    [lv] = vda3["children"]
    assert lv["type"] == "lvm"
    assert lv["name"] == "ubuntu--vg-ubuntu--lv"


def test_uefi_zfs(vmm):
    # the UEFI guided ZFS layout produces three partitions: an ESP at
    # /boot/efi, a partition for /boot, and a partition backing the root
    # pool (rpool).  For a 10 GiB disk / 4 GiB RAM no swap partition is
    # created, so the on-disk partition sizes are identical to the LVM
    # layout - the distinguishing check is the presence of the rpool zfs
    # pool and its datasets.
    #
    # The /boot partition is backed differently depending on platform:
    #   * pre-26.10 (unsigned GRUB): a separate bpool zfs pool, with a
    #     bpool/BOOT/ubuntu_* dataset mounted at /boot.
    #   * 26.10+ (signed GRUB): signed GRUB can no longer boot from ZFS, so
    #     /boot is a plain ext4 partition.  See
    #     subiquity/server/controllers/storage.py (Requirements.BOOT_EXT4)
    #     and https://discourse.ubuntu.com/t/streamlining-secure-boot-for-26-10/79069
    cc = """
      autoinstall:
        storage:
          layout:
            name: zfs
    """

    sut = vmm.install(
        firmware=Firmware.UEFI,
        disk_sizes_GiB=[10],
        cloud_config=cc,
    )

    [vda] = sut.lsblk()["blockdevices"]
    [vda1, vda2, vda3] = vda["children"]
    assert vda1["size"] == 538 * MiB
    assert vda2["size"] == 1792 * MiB
    assert vda3["size"] == 10 * GiB - 540 * MiB - 1792 * MiB

    zpools = set(sut.zpool_list())
    mountpoints = sut.zfs_mountpoints()

    # rpool is always present, with a dataset mounted at /.
    assert "rpool" in zpools
    assert "/target" in mountpoints
    assert mountpoints["/target"].startswith("rpool/ROOT/")

    if "bpool" in zpools:
        # pre-26.10: /boot is a bpool/BOOT/ubuntu_* zfs dataset, and both
        # pools are present.
        assert zpools == {"bpool", "rpool"}
        assert "/target/boot" in mountpoints
        assert mountpoints["/target/boot"].startswith("bpool/BOOT/")
    else:
        # 26.10+: /boot is a plain ext4 partition (vda2), so there is no
        # bpool and no /boot zfs dataset.  Only rpool is present.
        assert zpools == {"rpool"}
        assert "/target/boot" not in mountpoints
        # vda2 is the ext4 /boot partition.
        assert vda2["fstype"] == "ext4"
