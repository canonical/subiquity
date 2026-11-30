# Copyright 2025 Canonical, Ltd.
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

import unittest
from unittest import mock
from unittest.mock import patch

from subiquity.client.controllers.storage import StorageController
from subiquity.common.types.storage import (
    Disk,
    GuidedCapability,
    GuidedStorageTargetReformat,
    RecoveryKey,
)
from subiquity.ui.views.storage.guided import GuidedLVMView, summarize_device
from subiquitycore.testing import view_helpers


def make_disk(disk_id="sda", has_in_use_partition=False):
    return Disk(
        id=disk_id,
        label=disk_id,
        type="local disk",
        size=500 * (1 << 30),
        usage_labels=[],
        partitions=[],
        ok_for_guided=True,
        ptable="gpt",
        preserve=False,
        path="/dev/" + disk_id,
        boot_device=False,
        can_be_boot_device=True,
        model="",
        vendor="",
        has_in_use_partition=has_in_use_partition,
        requires_reformat=False,
    )


def make_lvm_target(disk_id="sda"):
    return GuidedStorageTargetReformat(
        disk_id=disk_id,
        allowed=[GuidedCapability.LVM, GuidedCapability.LVM_LUKS],
        disallowed=[],
    )


def make_controller():
    return mock.create_autospec(spec=StorageController)


class TestGuidedSummarizeDevice(unittest.TestCase):
    def test_install_media(self):
        d = Disk(
            id="disk-vda",
            label="My disk",
            type="local disk",
            size=1 << 30,
            usage_labels=["already formatted as iso9660", "in use"],
            partitions=[],
            ok_for_guided=True,
            ptable="gpt",
            preserve=True,
            path="/dev/vda",
            boot_device=False,
            can_be_boot_device=True,
            has_in_use_partition=True,
        )

        # In urwid, comparing two Text instances evaluates to false even if the
        # content is the same.
        # urwid.Text("foo") != urwid.Text("foo")
        # Let's define a function that will return True if args are the same.
        def noop(*args, **kwargs):
            return *args, dict(**kwargs)

        Text = noop
        # Also urwid will be unhappy if we don't pass a real Text instance to
        # info_minor, so mock it as well.
        info_minor = noop

        p_text = patch("subiquity.ui.views.storage.guided.Text", side_effect=Text)
        p_info_minor = patch(
            "subiquity.ui.views.storage.guided.Color.info_minor",
            side_effect=info_minor,
        )

        with p_text as m_text, p_info_minor as m_info_minor:
            row_disk, row_usage_labels = summarize_device(d)

        self.assertIsNone(row_disk[0])
        self.assertEqual(row_disk[1][0], (2, Text("My disk")))
        self.assertEqual(row_disk[1][1], Text("local disk"))
        self.assertEqual(row_disk[1][2], Text("1.000G", align="right"))

        self.assertIsNone(row_usage_labels[0])
        self.assertEqual(
            row_usage_labels[1][0],
            (4, info_minor(Text("already formatted as iso9660, in use"))),
        )

        m_text.assert_called()
        m_info_minor.assert_called_once()


class GuidedLVMViewTests(unittest.TestCase):
    def test_defaults_to_no_encryption(self):
        disk = make_disk()
        target = make_lvm_target()
        view = GuidedLVMView(make_controller(), target, {disk.id: disk})

        self.assertFalse(view.form.encrypt.value)
        self.assertFalse(view.form.luks_options.enabled)

    def test_no_encrypt_routes_to_lvm(self):
        disk = make_disk()
        target = make_lvm_target()
        controller = make_controller()
        view = GuidedLVMView(controller, target, {disk.id: disk})

        view.done(None)

        controller.guided_choice.assert_called_once()
        choice = controller.guided_choice.call_args.args[0]
        self.assertEqual(choice.capability, GuidedCapability.LVM)
        self.assertIsNone(choice.password)
        self.assertIsNone(choice.recovery_key)

    def test_encrypt_routes_to_lvm_luks(self):
        disk = make_disk()
        target = make_lvm_target()
        controller = make_controller()
        view = GuidedLVMView(controller, target, {disk.id: disk})
        view.form.encrypt.value = True
        luks_form = view.form.luks_options.widget.form
        view_helpers.enter_data(
            luks_form,
            {
                "passphrase": "passw0rd",
                "confirm_passphrase": "passw0rd",
                "recovery_key": False,
            },
        )

        view.done(None)

        choice = controller.guided_choice.call_args.args[0]
        self.assertEqual(choice.capability, GuidedCapability.LVM_LUKS)
        self.assertEqual(choice.password, "passw0rd")
        self.assertIsNone(choice.recovery_key)

    def test_encrypt_with_recovery_key(self):
        disk = make_disk()
        target = make_lvm_target()
        controller = make_controller()
        view = GuidedLVMView(controller, target, {disk.id: disk})
        view.form.encrypt.value = True
        luks_form = view.form.luks_options.widget.form
        view_helpers.enter_data(
            luks_form,
            {
                "passphrase": "passw0rd",
                "confirm_passphrase": "passw0rd",
                "recovery_key": True,
            },
        )

        view.done(None)

        choice = controller.guided_choice.call_args.args[0]
        self.assertEqual(choice.capability, GuidedCapability.LVM_LUKS)
        self.assertIsInstance(choice.recovery_key, RecoveryKey)

    def test_mismatched_passphrase_invalid(self):
        disk = make_disk()
        target = make_lvm_target()
        view = GuidedLVMView(make_controller(), target, {disk.id: disk})
        view.form.encrypt.value = True
        luks_form = view.form.luks_options.widget.form
        view_helpers.enter_data(
            luks_form,
            {
                "passphrase": "passw0rd",
                "confirm_passphrase": "different",
                "recovery_key": False,
            },
        )

        luks_form.confirm_passphrase.validate()
        self.assertTrue(luks_form.confirm_passphrase.in_error)
        self.assertTrue(view.form.has_validation_error())

    def test_matching_passphrase_valid(self):
        disk = make_disk()
        target = make_lvm_target()
        view = GuidedLVMView(make_controller(), target, {disk.id: disk})
        view.form.encrypt.value = True
        luks_form = view.form.luks_options.widget.form
        view_helpers.enter_data(
            luks_form,
            {
                "passphrase": "passw0rd",
                "confirm_passphrase": "passw0rd",
                "recovery_key": False,
            },
        )

        self.assertIsNone(luks_form.validate_confirm_passphrase())
        self.assertFalse(view.form.has_validation_error())

    def test_encrypt_with_no_passphrase_invalid(self):
        disk = make_disk()
        target = make_lvm_target()
        view = GuidedLVMView(make_controller(), target, {disk.id: disk})
        view.form.encrypt.value = True
        luks_form = view.form.luks_options.widget.form

        self.assertTrue(luks_form.passphrase.in_error)
        self.assertTrue(view.form.has_validation_error())

    def test_back_calls_cancel(self):
        disk = make_disk()
        target = make_lvm_target()
        controller = make_controller()
        view = GuidedLVMView(controller, target, {disk.id: disk})

        view.cancel(None)

        controller.cancel_lvm.assert_called_once()
