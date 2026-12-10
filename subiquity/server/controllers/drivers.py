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
import logging
from typing import Optional

from subiquity.common.apidef import API
from subiquity.common.types import Driver, DriversPayload, DriversResponse, DriverType
from subiquity.server.apt import OverlayCleanupError
from subiquity.server.controller import SubiquityController
from subiquity.server.controllers.source import SEARCH_DRIVERS_AUTOINSTALL_DEFAULT
from subiquity.server.types import InstallerChannels
from subiquity.server.ubuntu_drivers import (
    CommandNotFoundError,
    UbuntuDriversInterface,
    get_ubuntu_drivers_interface,
)
from subiquitycore.context import with_context

log = logging.getLogger("subiquity.server.controllers.drivers")


class DriversController(SubiquityController):
    endpoint = API.drivers

    autoinstall_key = model_name = "drivers"
    autoinstall_schema = {
        "type": "object",
        "properties": {
            "install": {
                "type": "boolean",
            },
        },
    }
    autoinstall_default = {"install": False}

    def __init__(self, app) -> None:
        super().__init__(app)
        self.ubuntu_drivers: Optional[UbuntuDriversInterface] = None

        self._list_drivers_task: Optional[asyncio.Task] = None
        self.list_drivers_done_event = asyncio.Event()
        self.configured_event = asyncio.Event()

    def make_autoinstall(self):
        return {
            "install": self.model.do_install,
        }

    def load_autoinstall_data(self, data):
        if data is not None and "install" in data:
            self.model.do_install = data["install"]

    def start(self):
        self._wait_apt = asyncio.Event()
        self.app.hub.subscribe(InstallerChannels.APT_CONFIGURED, self._wait_apt.set)
        self.app.hub.subscribe(
            (InstallerChannels.CONFIGURED, "source"), self.restart_querying_drivers_list
        )
        self.app.hub.subscribe(
            (InstallerChannels.CONFIGURED, "drivers"),
            self.configured_event.set,
        )
        self._send_drivers_decided_task = asyncio.create_task(
            self._send_drivers_decided()
        )

    def restart_querying_drivers_list(self):
        """Start querying the list of available drivers. This method can be
        invoked multiple times so we need to stop ongoing operations if the
        variant changes."""

        self.ubuntu_drivers = get_ubuntu_drivers_interface(self.app)

        self.model.deb_drivers = None
        self.list_drivers_done_event.clear()
        if self._list_drivers_task is not None:
            self._list_drivers_task.cancel()

        log.debug("source variant has been set. Querying list of drivers.")
        self._list_drivers_task = asyncio.create_task(self._list_drivers())

    @with_context()
    async def _list_drivers(self, *, context):
        with context.child("wait_apt"):
            await self._wait_apt.wait()
        # The APT_CONFIGURED event (which unblocks _wait_apt.wait) is sent
        # after the user confirms the destruction changes. At this point, the
        # source is already mounted so the user can't go back all the way to
        # the source screen to enable/disable the "search drivers" checkbox.
        if not self.app.controllers.Source.model.search_drivers:
            self.model.deb_drivers = []
            self.list_drivers_done_event.set()
            return
        apt = self.app.controllers.Mirror.final_apt_configurer
        try:
            async with apt.overlay() as d:
                try:
                    # Make sure ubuntu-drivers is available.
                    await self.ubuntu_drivers.ensure_cmd_exists(d.mountpoint)
                except CommandNotFoundError:
                    self.model.deb_drivers = []
                else:
                    self.model.deb_drivers = await self.ubuntu_drivers.list_drivers(
                        root_dir=d.mountpoint, context=context
                    )
        except OverlayCleanupError:
            log.exception("Failed to cleanup overlay. Continuing anyway.")
        self.list_drivers_done_event.set()
        log.debug("Available drivers to install: %s", self.model.deb_drivers)

    async def _send_drivers_decided(self):
        await self.list_drivers_done_event.wait()
        if self.model.deb_drivers:
            # If there are drivers, we need to wait until all
            # postinstall models are configured before we can be sure
            # if the user will change their mind or not.
            await self.app.base_model.wait_postinstall()
        await self.app.hub.abroadcast(InstallerChannels.DRIVERS_DECIDED)

    async def GET(self, wait: bool = False) -> DriversResponse:
        local_only = not self.app.base_model.network.has_network
        if wait:
            await self.list_drivers_done_event.wait()

        search_drivers = self.app.controllers.Source.model.search_drivers
        if search_drivers is SEARCH_DRIVERS_AUTOINSTALL_DEFAULT:
            search_drivers = True

        storage_ctrler = self.app.controllers.Storage
        if self.model.deb_drivers and storage_ctrler.use_snapd_install_api():
            # Having deb-drivers implies that the storage model is configured
            # (otherwise, we'd still be waiting) so we can access the
            # variation info (if TPM/FDE).
            drivers = [
                Driver(type=DriverType.KERNEL_COMPONENT, name=name)
                for name in self.model.matching_kernel_components(
                    storage_ctrler._info.available_kernel_components
                )
            ]
        else:
            if self.model.deb_drivers is None:
                drivers = None
            else:
                drivers = [
                    Driver(type=DriverType.DEB, name=name)
                    for name in self.model.deb_drivers
                ]
        return DriversResponse(
            install=self.model.do_install,
            drivers=drivers,
            local_only=local_only,
            search_drivers=search_drivers,
        )

    async def POST(self, data: DriversPayload) -> None:
        self.model.do_install = data.install
        await self.configured()
