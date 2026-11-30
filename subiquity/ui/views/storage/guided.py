# Copyright 2017 Canonical, Ltd.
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
import pathlib
from typing import Any, Optional

import attr
from urwid import Text, connect_signal

from subiquity.common.types.storage import (
    Disk,
    Gap,
    GuidedCapability,
    GuidedChoiceV2,
    GuidedDisallowedCapabilityReason,
    GuidedStorageTarget,
    GuidedStorageTargetEraseInstall,
    GuidedStorageTargetManual,
    GuidedStorageTargetReformat,
    GuidedStorageTargetResize,
    GuidedStorageTargetUseGap,
    Partition,
    RecoveryKey,
)
from subiquity.models.storage import humanize_size
from subiquitycore.ui.buttons import forward_btn, other_btn
from subiquitycore.ui.container import ListBox
from subiquitycore.ui.form import (
    NO_CAPTION,
    NO_HELP,
    BooleanField,
    ChoiceField,
    Form,
    PasswordField,
    RadioButtonField,
    SubForm,
    SubFormField,
)
from subiquitycore.ui.selector import Option
from subiquitycore.ui.stretchy import Stretchy
from subiquitycore.ui.table import TablePile, TableRow
from subiquitycore.ui.utils import Color, rewrap, screen
from subiquitycore.view import BaseView

log = logging.getLogger("subiquity.ui.views.storage.guided")


class LUKSOptionsForm(SubForm):
    passphrase = PasswordField(_("Passphrase:"))
    confirm_passphrase = PasswordField(_("Confirm passphrase:"))
    recovery_key = BooleanField(
        _("Also create a recovery key"),
        help=_(
            "The key will be stored as"
            " ~/recovery-key.txt in the live system and will"
            " be copied to /var/log/installer/ in the target"
            " system."
        ),
    )

    def validate_passphrase(self):
        if len(self.passphrase.value) < 1:
            return _("Passphrase must be set")

    def validate_confirm_passphrase(self):
        if self.passphrase.value != self.confirm_passphrase.value:
            return _("Passphrases do not match")


class LVMOptionsForm(Form):
    cancel_label = _("Back")

    def __init__(self):
        super().__init__(initial={"encrypt": False})
        connect_signal(self.encrypt.widget, "change", self._toggle)
        self.luks_options.enabled = self.encrypt.value

    def _toggle(self, sender, encrypt: bool) -> None:
        self.luks_options.enabled = encrypt
        self.validated()

    encrypt = BooleanField(_("Encrypt the LVM group with LUKS"), help=NO_HELP)
    luks_options = SubFormField(LUKSOptionsForm, "", help=NO_HELP)


class GuidedLVMView(BaseView):
    """
    ┌────────────────────────────────────────────────────────────────────┐
    │                                                                    │
    │  You chose to set up the LVM group on sda (500.000G).              │
    │  Encrypt the LVM group with LUKS?                                  │
    │                                                                    │
    │    [X]  Encrypt the LVM group with LUKS                            │
    │                                                                    │
    │      Passphrase:         [ ********                  ]             │
    │      Confirm passphrase: [ ********                  ]             │
    │                                                                    │
    │      [ ] Also create a recovery key                                │
    │                                                                    │
    │                          [ Done ]   [ Back ]                       │
    └────────────────────────────────────────────────────────────────────┘
    """

    title = _("LVM encryption")

    def __init__(
        self,
        controller,
        target: GuidedStorageTargetReformat,
        disk_by_id: dict[str, Disk],
    ):
        self.controller = controller
        self.target = target
        self.disk = disk_by_id[target.disk_id]
        self.form = LVMOptionsForm()

        connect_signal(self.form, "submit", self.done)
        connect_signal(self.form, "cancel", self.cancel)

        excerpt = _(
            "You chose to set up the LVM group on {disk_id} ({size}).\n"
            "Encrypt the LVM group with LUKS?"
        ).format(disk_id=self.disk.label, size=humanize_size(self.disk.size))

        super().__init__(self.form.as_screen(focus_buttons=False, excerpt=excerpt))

    def done(self, sender):
        results = self.form.as_data()
        if results["encrypt"]:
            recovery_key: Optional[RecoveryKey] = None
            if results["luks_options"]["recovery_key"]:
                recovery_key = RecoveryKey(
                    live_location=str(pathlib.Path("~/recovery-key.txt").expanduser()),
                    backup_location="var/log/installer/recovery-key.txt",
                )
            choice = GuidedChoiceV2(
                target=self.target,
                capability=GuidedCapability.LVM_LUKS,
                password=results["luks_options"]["passphrase"],
                recovery_key=recovery_key,
            )
        else:
            choice = GuidedChoiceV2(
                target=self.target,
                capability=GuidedCapability.LVM,
            )
        self.controller.guided_choice(choice)

    def cancel(self, btn=None):
        self.controller.cancel_lvm()


subtitle = _("Configure a guided storage layout, or create a custom one:")


def summarize_device(disk: Disk) -> list[Any]:
    label = disk.label
    rows = [
        (
            # Partial reformat is only supported when using the storage v2 API.
            # Skip scenarios that have in-use partitions.
            disk if not disk.has_in_use_partition else None,
            [
                (2, Text(label)),
                Text(disk.type),
                Text(humanize_size(disk.size), align="right"),
            ],
        )
    ]
    if disk.partitions:
        for part in disk.partitions:
            if isinstance(part, Partition):
                details = ", ".join(part.annotations)
                rows.append(
                    (
                        part,
                        [
                            Text(_("partition {number}").format(number=part.number)),
                            (2, Text(details)),
                            Text(humanize_size(part.size), align="right"),
                        ],
                    )
                )
            elif isinstance(part, Gap):
                # If desired, we could show gaps here.  It is less critical,
                # given that the context is reformatting full disks and the
                # partition display is showing what is about to be lost.
                pass
            else:
                raise Exception(f"unhandled partition type {part}")
    else:
        rows.append((None, [(4, Color.info_minor(Text(", ".join(disk.usage_labels))))]))
    return rows


@attr.s(auto_attribs=True)
class TPMChoice:
    enabled: bool
    default: bool
    help: str


tpm_help_texts = {
    "AVAILABLE_CAN_BE_DESELECTED": _(
        "The entire disk will be encrypted and protected by the "
        "TPM. If this option is deselected, the disk will be "
        "unencrypted and without any protection."
    ),
    "AVAILABLE_CANNOT_BE_DESELECTED": _(
        "The entire disk will be encrypted and protected by the TPM."
    ),
    "UNAVAILABLE":
    # for translators: 'reason' is the reason FDE is unavailable.
    _(
        "TPM backed full-disk encryption is not available "
        'on this device (the reason given was "{reason}").'
    ),
}

choices = {
    GuidedCapability.CORE_BOOT_ENCRYPTED: TPMChoice(
        enabled=False,
        default=True,
        help=tpm_help_texts["AVAILABLE_CANNOT_BE_DESELECTED"],
    ),
    GuidedCapability.CORE_BOOT_UNENCRYPTED: TPMChoice(
        enabled=False, default=False, help=tpm_help_texts["UNAVAILABLE"]
    ),
    GuidedCapability.CORE_BOOT_PREFER_ENCRYPTED: TPMChoice(
        enabled=True, default=True, help=tpm_help_texts["AVAILABLE_CAN_BE_DESELECTED"]
    ),
    GuidedCapability.CORE_BOOT_PREFER_UNENCRYPTED: TPMChoice(
        enabled=True, default=False, help=tpm_help_texts["AVAILABLE_CAN_BE_DESELECTED"]
    ),
}


class GuidedChoiceForm(SubForm):
    disk = ChoiceField(caption=NO_CAPTION, help=NO_HELP, choices=["x"])
    use_lvm = BooleanField(
        _("Set up this disk as an LVM group  (encryption optional)"),
        help=_("You can choose to encrypt the LVM group with LUKS on the next screen."),
    )
    use_tpm = BooleanField(_("Full disk encryption with TPM"))

    def __init__(self, parent):
        super().__init__(parent, initial={"use_lvm": True})
        self.tpm_choice = None

        options = []
        tables = []
        initial = -1

        all_caps = set()

        for target in parent.targets:
            all_caps.update(target.allowed)
            all_caps.update(d.capability for d in target.disallowed)
            disk = parent.disk_by_id[target.disk_id]
            for obj, cells in summarize_device(disk):
                table = TablePile([TableRow(cells)])
                tables.append(table)
                if obj is disk and target.allowed:
                    if initial < 0:
                        initial = len(options)
                    val = target
                else:
                    val = None
                options.append(Option((table, val is not None, val)))

        t0 = tables[0]
        for t in tables[1:]:
            t0.bind(t)

        self.disk.widget.options = options
        self.disk.widget.index = initial
        connect_signal(self.disk.widget, "select", self._select_disk)
        self._select_disk(None, self.disk.value)

        if GuidedCapability.LVM not in all_caps:
            self.remove_field("use_lvm")
        core_boot_caps = [c for c in all_caps if c.is_core_boot()]
        if not core_boot_caps:
            self.remove_field("use_tpm")

    def _select_disk(self, sender, val):
        self.use_lvm.enabled = GuidedCapability.LVM in val.allowed
        core_boot_caps = [c for c in val.allowed if c.is_core_boot()]
        if core_boot_caps:
            assert len(val.allowed) == 1
            cap = core_boot_caps[0]
            reason = ""
            for disallowed in val.disallowed:
                if disallowed.capability == GuidedCapability.CORE_BOOT_ENCRYPTED:
                    reason = disallowed.message
            self.tpm_choice = choices[cap]
            self.use_tpm.enabled = self.tpm_choice.enabled
            self.use_tpm.value = self.tpm_choice.default
            self.use_tpm.help = self.tpm_choice.help
            self.use_tpm.help = self.tpm_choice.help.format(reason=reason)
        else:
            self.use_tpm.enabled = False
            core_boot_disallowed = [
                d for d in val.disallowed if d.capability.is_core_boot()
            ]
            if core_boot_disallowed:
                self.use_tpm.help = core_boot_disallowed[0].message
            else:
                self.use_tpm.help = ""

            self.tpm_choice = None


class GuidedForm(Form):
    group = []

    guided = RadioButtonField(group, _("Use an entire disk"), help=NO_HELP)
    guided_choice = SubFormField(GuidedChoiceForm, "", help=NO_HELP)
    custom = RadioButtonField(group, _("Custom storage layout"), help=NO_HELP)

    cancel_label = _("Back")

    def __init__(self, targets, disk_by_id):
        self.targets = targets
        self.disk_by_id = disk_by_id
        super().__init__()
        connect_signal(self.guided.widget, "change", self._toggle_guided)

    def _toggle_guided(self, sender, new_value):
        self.guided_choice.enabled = new_value
        self.validated()


HELP = _("""

The "Use an entire disk" option installs Ubuntu onto the selected disk,
replacing any partitions and data already there.

If the platform requires it, a bootloader partition is created on the disk.

If you choose to use LVM, two additional partitions are then created,
one for /boot and one covering the rest of the disk. An LVM volume
group is created containing the large partition. A logical volume is
created for the root filesystem, sized using some simple heuristic. It
can easily be enlarged with standard LVM command line tools (or on the
next screen).

You can also choose to encrypt LVM volume group. This will require
setting a passphrase, that one will need to type on every boot before
the system boots.

If you do not choose to use LVM, a single partition is created covering the
rest of the disk which is then formatted as ext4 and mounted at /.

In either case, you will still have a chance to review and modify the results.

If you choose to use a custom storage layout, no changes are made to the disks
and you will have to, at a minimum, select a boot disk and mount a filesystem
at /.

""")


no_big_disks = _("""
Block probing did not discover any disks big enough to support guided storage
configuration. Manual configuration may still be possible.
""")


no_disks = _("""
Block probing did not discover any disks. Unfortunately this means that
installation will not be possible.
""")


class CapabilitySelectionStretchy(Stretchy):
    def __init__(
        self, parent: "GuidedDiskSelectionViewV2Debug", *, target, allowed_capabilities
    ) -> None:
        self.parent = parent
        self.target = target

        buttons = []
        for cap in allowed_capabilities:
            label = cap.name.replace("_", " ").title()
            buttons.append(
                forward_btn(label=label, on_press=self.proceed, user_arg=cap)
            )

        return super().__init__("Capability", buttons, 0, 0)

    def proceed(self, sender, cap: GuidedCapability):
        self.parent.controller.guided_choice(
            GuidedChoiceV2(target=self.target, capability=cap)
        )


class GuidedDiskSelectionViewV2Debug(BaseView):
    title = "Guided storage configuration for storage version 2 (only for debugging)"

    desc = """
/!\\ This view is only for debugging. Its goal is to make it easier to reproduce \
some storage-version=2 bugs that may have occurred using the desktop installer.

Considerations:
 * The view is incomplete, has no translations, might crash in some scenarios, use \
it at your own risk...
 * Parameters of allowed capabilities (e.g., passphrase for LVM+LUKS) are not supported.
 * For target resize, the recommended size will be used (no slider is implemented).
 """

    def __init__(
        self,
        controller,
        targets: list[GuidedStorageTarget],
        disk_by_id: dict[str, Disk],
    ):
        self.controller = controller

        buttons = []

        for target in targets:
            if isinstance(target, GuidedStorageTargetManual):
                label = "Manual partitioning"
            elif isinstance(target, GuidedStorageTargetReformat):
                label = "Install to {} after wiping it".format(target.disk_id)
            elif isinstance(target, GuidedStorageTargetUseGap):
                label = "Install to {} in {} gap at offset {}".format(
                    target.disk_id,
                    humanize_size(target.gap.size),
                    target.gap.offset,
                )
            elif isinstance(
                target, (GuidedStorageTargetEraseInstall, GuidedStorageTargetResize)
            ):
                partition = next(
                    iter(
                        [
                            p
                            for p in disk_by_id[target.disk_id].partitions
                            if isinstance(p, Partition)
                            and p.number == target.partition_number
                        ]
                    )
                )
                if isinstance(target, GuidedStorageTargetEraseInstall):
                    label = (
                        "Install to {} after erasing p{} ({}) which contains {}".format(
                            target.disk_id,
                            partition.number,
                            humanize_size(partition.size),
                            partition.os,
                        )
                    )
                else:
                    label = (
                        "Install to {} after resizing p{} (currently {}) to {}".format(
                            target.disk_id,
                            partition.number,
                            humanize_size(partition.size),
                            humanize_size(target.recommended),
                        )
                    )
            else:
                label = f"Unsupported scenario ({type(target)})"

            buttons.append(
                forward_btn(label=label, on_press=self.proceed, user_arg=target)
            )

        return super().__init__(
            screen(
                ListBox(buttons),
                focus_buttons=False,
                narrow_rows=True,
                buttons=None,
                excerpt=self.desc,
            )
        )

    def proceed(self, sender, target: GuidedStorageTarget):
        if isinstance(target, GuidedStorageTargetManual):
            self.controller.guided_choice(
                GuidedChoiceV2(target=target, capability=GuidedCapability.MANUAL)
            )
        elif isinstance(
            target,
            (
                GuidedStorageTargetReformat,
                GuidedStorageTargetUseGap,
                GuidedStorageTargetEraseInstall,
                GuidedStorageTargetResize,
            ),
        ):
            if isinstance(target, GuidedStorageTargetResize):
                # Feel free to add a slider or something to configure the size...
                target.new_size = target.recommended
            # The overlay will call the controller or close itself
            self.show_stretchy_overlay(
                CapabilitySelectionStretchy(
                    parent=self, target=target, allowed_capabilities=target.allowed
                )
            )


class GuidedDiskSelectionView(BaseView):
    """
    ┌────────────────────────────────────────────────────────────────────┐
    │                                                                    │
    │  Configure a guided storage layout, or create a custom one:        │
    │                                                                    │
    │  ( ) Use an entire disk                                            │
    │                                                                    │
    │    [ sda  local disk  500.000G  ▾ ]                                │
    │                                                                    │
    │    [X] Set up this disk as an LVM group  (encryption optional)     │
    │                                                                    │
    │  ( ) Custom storage layout                                         │
    │                                                                    │
    │                          [ Done ]   [ Back ]                       │
    └────────────────────────────────────────────────────────────────────┘
    """

    title = _("Guided storage configuration")

    def __init__(self, controller, targets, disk_by_id):
        self.controller = controller

        reformats = []
        any_ok = False
        offer_manual = False
        encryption_unavail_reason = ""
        GCDR = GuidedDisallowedCapabilityReason

        for target in targets:
            if isinstance(target, GuidedStorageTargetManual):
                offer_manual = True
            if not isinstance(target, GuidedStorageTargetReformat):
                continue
            reformats.append(target)
            # v2 guided will advertise "partial" reformat scenarios (i.e.,
            # where at least one partition is in use). We don't want to offer
            # that in v1 guided so check for in-use partitions.
            if target.allowed and not disk_by_id[target.disk_id].has_in_use_partition:
                any_ok = True
            for disallowed in target.disallowed:
                if disallowed.reason == GCDR.CORE_BOOT_ENCRYPTION_UNAVAILABLE:
                    encryption_unavail_reason = disallowed.message

        if any_ok:
            show_form = self.form = GuidedForm(targets=reformats, disk_by_id=disk_by_id)

            if not offer_manual:
                show_form = self.form.guided_choice.widget.form
                excerpt = _("Choose a disk to install to:")
            else:
                excerpt = _(subtitle)

            connect_signal(show_form, "submit", self.done)
            connect_signal(show_form, "cancel", self.cancel)

            super().__init__(
                show_form.as_screen(focus_buttons=False, excerpt=_(excerpt))
            )
        elif encryption_unavail_reason:
            super().__init__(
                screen(
                    [Text(rewrap(_(encryption_unavail_reason)))],
                    [other_btn(_("Back"), on_press=self.cancel)],
                    excerpt=_("Cannot install core boot classic system"),
                )
            )
        elif disk_by_id and offer_manual:
            super().__init__(
                screen(
                    [Text(rewrap(_(no_big_disks)))],
                    [
                        other_btn(_("OK"), on_press=self.manual),
                        other_btn(_("Back"), on_press=self.cancel),
                    ],
                )
            )
        else:
            super().__init__(
                screen(
                    [Text(rewrap(_(no_disks)))],
                    [
                        other_btn(_("Back"), on_press=self.cancel),
                        other_btn(_("Refresh"), on_press=self.refresh),
                    ],
                )
            )

    def local_help(self):
        return (_("Help on guided storage configuration"), rewrap(_(HELP)))

    def done(self, sender):
        results = self.form.as_data()
        if results["guided"]:
            guided_choice = results["guided_choice"]
            target = guided_choice["disk"]
            tpm_choice = self.form.guided_choice.widget.form.tpm_choice
            if tpm_choice is not None:
                if guided_choice.get("use_tpm", tpm_choice.default):
                    capability = GuidedCapability.CORE_BOOT_ENCRYPTED
                else:
                    capability = GuidedCapability.CORE_BOOT_UNENCRYPTED
                self.controller.guided_choice(
                    GuidedChoiceV2(target=target, capability=capability)
                )
            elif guided_choice.get("use_lvm", False):
                self.controller.guided_lvm(target, self.form.disk_by_id)
            else:
                if GuidedCapability.DD in target.allowed:
                    capability = GuidedCapability.DD
                else:
                    capability = GuidedCapability.DIRECT
                self.controller.guided_choice(
                    GuidedChoiceV2(target=target, capability=capability)
                )
        else:
            self.controller.guided_choice(
                GuidedChoiceV2(
                    target=GuidedStorageTargetManual(),
                    capability=GuidedCapability.MANUAL,
                )
            )

    def manual(self, sender):
        self.controller.guided_choice(
            GuidedChoiceV2(
                target=GuidedStorageTargetManual(),
                capability=GuidedCapability.MANUAL,
            )
        )

    def refresh(self, sender):
        self.controller.guided()

    def cancel(self, btn=None):
        self.controller.cancel()
