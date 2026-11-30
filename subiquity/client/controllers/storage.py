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
import logging
from typing import Callable, Optional

from subiquity.client.controller import SubiquityTuiController
from subiquity.common.os import read_ubuntu_info
from subiquity.common.storage import gaps
from subiquity.common.storage.manipulator import StorageManipulator
from subiquity.common.types.storage import (
    Disk,
    GuidedCapability,
    GuidedChoiceV2,
    GuidedStorageResponseV2,
    GuidedStorageTargetManual,
    GuidedStorageTargetReformat,
    ProbeStatus,
    StorageResponse,
    StorageResponseV2,
)
from subiquity.models.storage import (
    ActionRenderMode,
    FirmwareType,
    StorageModel,
    raidlevels_by_value,
)
from subiquity.ui.views import GuidedDiskSelectionView, StorageView
from subiquity.ui.views.storage.guided import (
    GuidedDiskSelectionViewV2Debug,
    GuidedLVMView,
)
from subiquity.ui.views.storage.probing import ProbingFailed, SlowProbing
from subiquitycore.async_helpers import run_bg_task
from subiquitycore.view import BaseView

log = logging.getLogger("subiquity.client.controllers.storage")


class StorageController(SubiquityTuiController, StorageManipulator):
    endpoint_name = "storage"

    def __init__(self, app):
        super().__init__(app)
        self.model = None
        self.answers.setdefault("guided", False)
        self.answers.setdefault("tpm-default", False)
        self.answers.setdefault("guided-index", 0)
        self.answers.setdefault("manual", [])
        self.current_view: Optional[BaseView] = None

    async def make_ui(self) -> Callable[[], BaseView]:
        def get_current_view() -> BaseView:
            assert self.current_view is not None
            return self.current_view

        # Move somewhere else, maybe?
        self.supports_nvme_tcp_booting = (
            await self.endpoint.supports_nvme_tcp_booting.GET(wait=True)
        )

        status: GuidedStorageResponseV2 = await self.endpoint.v2.guided.GET()
        if status.status == ProbeStatus.PROBING:
            run_bg_task(self._wait_for_probing())
            self.current_view = SlowProbing(self)
        else:
            self.current_view = await self.make_guided_ui(status)
        # NOTE: If we return a BaseView instance directly here, we have no
        # guarantee that it will be displayed on the screen by the time the
        # probing operation finishes. Therefore, to allow us to reliably
        # replace the screen by the "Guided Storage" when the probing operation
        # finishes, we add a level of indirection.
        # In essence, this allows us to make modifications to the screen
        # that eventually will be displayed.
        # This is mostly a workaround for the issue described in LP #1968161
        return get_current_view

    async def _wait_for_probing(self):
        status = await self.endpoint.v2.guided.GET(wait=True)
        self.current_view = await self.make_guided_ui(status)
        if isinstance(self.ui.body, SlowProbing):
            self.ui.set_body(self.current_view)
            await self.app.redraw_screen()
        else:
            log.debug("not refreshing the display. Current display is %r", self.ui.body)

    async def make_guided_ui(
        self,
        status: GuidedStorageResponseV2,
    ) -> GuidedDiskSelectionView | GuidedDiskSelectionViewV2Debug:
        if status.status == ProbeStatus.FAILED:
            self.app.show_error_report(status.error_report)
            return ProbingFailed(self, status.error_report)

        response: StorageResponseV2 = await self.endpoint.v2.GET(include_raid=True)

        disk_by_id = {disk.id: disk for disk in response.disks}

        if status.error_report:
            self.app.show_error_report(status.error_report)

        if not self.app.opts.debug_sv2_guided:
            cls = GuidedDiskSelectionView
        else:
            cls = GuidedDiskSelectionViewV2Debug

        return cls(self, status.targets, disk_by_id)

    async def run_answers(self):
        # Wait for probing to finish.
        while not isinstance(self.ui.body, GuidedDiskSelectionView):
            await asyncio.sleep(0.1)

        if self.answers["tpm-default"]:
            self.app.answers["storage-confirmed"] = True
            self.ui.body.done(self.ui.body.form)
        if self.answers["guided"]:
            form = self.ui.body.form
            targets = form.targets
            if "guided-index" in self.answers:
                target = targets[self.answers["guided-index"]]
            elif "guided-label" in self.answers:
                label = self.answers["guided-label"]
                disk_by_id = form.disk_by_id
                [target] = [t for t in targets if disk_by_id[t.disk_id].label == label]
            else:
                target = targets[0]
            form.disk.value = target
            form._select_disk(None, target)
            method = self.answers.get("guided-method")
            passphrase = self.answers.get("guided-passphrase")
            if method == "lvm" and form._field_present("choice_lvm"):
                form.choice_lvm.widget.set_state(True)
                self.ui.body.done(None)
                # Selecting LVM pushes the dedicated LVM/encryption screen,
                # which must also be completed (with or without encryption)
                # before the flow advances to the storage view.
                while not isinstance(self.ui.body, GuidedLVMView):
                    await asyncio.sleep(0.1)
                lvm_form = self.ui.body.form
                if passphrase is not None:
                    lvm_form.encrypt.value = True
                    luks_form = lvm_form.luks_options.widget.form
                    luks_form.passphrase.value = passphrase
                    luks_form.confirm_passphrase.value = passphrase
                    luks_form.recovery_key.value = False
                else:
                    lvm_form.encrypt.value = False
                self.ui.body.done(lvm_form)
            elif method in ("direct", None) and form._field_present("choice_direct"):
                form.choice_direct.widget.set_state(True)
                self.ui.body.done(None)
            else:
                # The default radio was already selected by _select_disk
                # (e.g. a core-boot-classic disk with no DIRECT/LVM option).
                self.ui.body.done(None)
            self.app.answers["storage-confirmed"] = True
            while not isinstance(self.ui.body, StorageView):
                await asyncio.sleep(0.1)
            self.finish()
        elif self.answers["manual"]:
            await self._guided_choice(
                GuidedChoiceV2(
                    target=GuidedStorageTargetManual(),
                    capability=GuidedCapability.MANUAL,
                )
            )
            await self._run_actions(self.answers["manual"])
            self.answers["manual"] = []

    def _action_get(self, id):
        dev_spec = id[0].split()
        dev = None
        if dev_spec[0] == "disk":
            if dev_spec[1] == "index":
                dev = self.model.all_disks()[int(dev_spec[2])]
            elif dev_spec[1] == "serial":
                dev = self.model._one(type="disk", serial=dev_spec[2])
        elif dev_spec[0] == "raid":
            if dev_spec[1] == "name":
                for r in self.model.all_raids():
                    if r.name == dev_spec[2]:
                        dev = r
                        break
        elif dev_spec[0] == "volgroup":
            if dev_spec[1] == "name":
                for r in self.model.all_volgroups():
                    if r.name == dev_spec[2]:
                        dev = r
                        break
        if dev is None:
            raise Exception("could not resolve {}".format(id))
        if len(id) > 1:
            part, index = id[1].split()
            if part == "part":
                return dev.partitions()[int(index)]
        else:
            return dev
        raise Exception("could not resolve {}".format(id))

    def _action_clean_devices_raid(self, devices):
        r = {self._action_get(d): v for d, v in zip(devices[::2], devices[1::2])}
        for d in r:
            assert d.ok_for_raid
        return r

    def _action_clean_devices_vg(self, devices):
        r = {self._action_get(d): "active" for d in devices}
        for d in r:
            assert d.ok_for_lvm_vg
        return r

    def _action_clean_level(self, level):
        return raidlevels_by_value[level]

    async def _answers_action(self, action):
        from subiquity.ui.views.storage.delete import (
            ConfirmDeleteStretchy,
            ConfirmReformatStretchy,
        )
        from subiquitycore.ui.stretchy import StretchyOverlay

        log.debug("_answers_action %r", action)
        if "obj" in action:
            obj = self._action_get(action["obj"])
            action_name = action["action"]
            if action_name == "MAKE_BOOT":
                action_name = "TOGGLE_BOOT"
            if action_name == "CREATE_LV":
                action_name = "PARTITION"
            if action_name == "PARTITION":
                obj = gaps.largest_gap(obj)
            meth = getattr(
                self.ui.body.avail_list, "_{}_{}".format(obj.type, action_name)
            )
            meth(obj)
            yield
            body = self.ui.body._w
            if not isinstance(body, StretchyOverlay):
                return
            if isinstance(
                body.stretchy, (ConfirmDeleteStretchy, ConfirmReformatStretchy)
            ):
                if action.get("submit", True):
                    body.stretchy.confirm()
            else:
                async for _ in self._enter_form_data(
                    body.stretchy.form, action["data"], action.get("submit", True)
                ):
                    pass
        elif action["action"] == "create-raid":
            self.ui.body.create_raid()
            yield
            body = self.ui.body._w
            async for _ in self._enter_form_data(
                body.stretchy.form,
                action["data"],
                action.get("submit", True),
                clean_suffix="raid",
            ):
                pass
        elif action["action"] == "create-vg":
            self.ui.body.create_vg()
            yield
            body = self.ui.body._w
            async for _ in self._enter_form_data(
                body.stretchy.form,
                action["data"],
                action.get("submit", True),
                clean_suffix="vg",
            ):
                pass
        elif action["action"] == "done":
            if not self.ui.body.done_btn.enabled:
                raise Exception("answers did not provide complete fs config")
            self.app.answers["storage-confirmed"] = True
            self.finish()
        else:
            raise Exception("could not process action {}".format(action))

    async def _guided_choice(self, choice: GuidedChoiceV2):
        async def v2_guided_POST_with_v1_response() -> StorageResponse:
            await self.endpoint.v2.guided.POST(choice)
            # Avoid a PROBING response (config=None) if probert is running.
            return await self.endpoint.GET(use_cached_result=True)

        coro = v2_guided_POST_with_v1_response()
        if not choice.capability.supports_manual_customization():
            await self.app.next_screen(coro)
            return
        status = await self.app.wait_with_progress(coro)
        # Technically, we don't know if NVMe/TCP support was detected or
        # specified on CLI ; but that's okay.
        self.model = StorageModel(
            status.firmware_type,
            root="/",
            dry_run=self.app.opts.dry_run,
            opt_supports_nvme_tcp_booting=self.supports_nvme_tcp_booting,
        )
        self.model.load_server_data(status)
        if self.model.firmware_type == FirmwareType.PREP:
            self.supports_resilient_boot = False
        else:
            info = read_ubuntu_info(dry_run=self.app.opts.dry_run)
            self.supports_resilient_boot = info.version_number() >= (20, 4)
        self.ui.set_body(StorageView(self.model, self))

    def guided_choice(self, choice):
        async def show_guided_and_redraw():
            await self._guided_choice(choice)
            await self.app.redraw_screen()

        run_bg_task(show_guided_and_redraw())

    def guided_lvm(
        self,
        target: GuidedStorageTargetReformat,
        disk_by_id: dict[str, Disk],
    ):
        async def show_lvm_and_redraw():
            self.ui.set_body(GuidedLVMView(self, target, disk_by_id))
            await self.app.redraw_screen()

        run_bg_task(show_lvm_and_redraw())

    async def _guided(self):
        self.ui.set_body((await self.make_ui())())

    def guided(self):
        async def guided_and_redraw():
            await self._guided()
            await self.app.redraw_screen()

        run_bg_task(guided_and_redraw())

    cancel_lvm = guided

    def reset(self, refresh_view: bool) -> None:
        async def reset_and_redraw():
            await self._reset(refresh_view)
            await self.app.redraw_screen()

        log.info("Resetting Storage model")
        self.app.ui.block_input = True

        run_bg_task(reset_and_redraw())

    async def _reset(self, refresh_view: bool) -> None:
        async def v2_reset_with_v1_response() -> StorageResponse:
            await self.endpoint.v2.reset.POST()
            return await self.endpoint.GET(use_cached_result=True)

        status = await v2_reset_with_v1_response()
        self.app.ui.block_input = False
        self.model.load_server_data(status)
        if refresh_view:
            self.ui.set_body(StorageView(self.model, self))

    def cancel(self):
        self.app.request_prev_screen()

    def finish(self):
        log.debug("StorageController.finish next_screen")
        self.app.request_next_screen(
            self.endpoint.POST(
                self.model._render_actions(mode=ActionRenderMode.FOR_API_CLIENT)
            )
        )
