# Copyright 2026 Canonical, Ltd.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, version 3.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Controller for showing the TPM/FDE recovery key before reboot."""

import asyncio
import logging

import aiohttp

from subiquity.client.controller import SubiquityTuiController
from subiquity.common.types import ApplicationState
from subiquity.ui.views.recovery_key import RecoveryKeyView
from subiquitycore.tuicontroller import Skip

log = logging.getLogger("subiquity.client.controllers.recovery_key")


class RecoveryKeyController(SubiquityTuiController):
    """Show the TPM/FDE recovery key before the user can reboot."""

    async def make_ui(self) -> RecoveryKeyView:
        """Show the recovery key for a TPM/FDE install, or skip the screen."""
        # Consuming /storage/v2/core_boot_status before confirmation has
        # occurred can return the wrong information. In normal scenarios
        # though, the recovery-key screen is shown late enough so it should
        # not be a problem.
        status = await self.app.client.storage.v2.core_boot_status.GET()
        if not status.use_tpm:
            raise Skip
        if not self.app.interactive:
            raise Skip
        key = await self._wait_for_recovery_key()
        return RecoveryKeyView(self, key)

    async def _wait_for_recovery_key(self) -> str:
        """Block until the server has generated the recovery key.

        The key is only held in memory (by snapd and the installer); it is
        not persisted to disk, so this screen is the only chance the user
        has to record it.

        The key fetch is raced against a status poll so that an install
        error skips to Progress (which shows the report) and a terminal
        DONE state cannot wedge the loop. A fetch failure (server
        unreachable) propagates as an installer error rather than silently
        losing the only copy of the key.
        """
        key_task = asyncio.create_task(
            self.app.client.storage.v2.core_boot_recovery_key.GET(wait=True)
        )
        app_state = None
        status_task = None
        try:
            while True:
                status_task = asyncio.create_task(
                    self.app.client.meta.status.GET(cur=app_state)
                )
                await asyncio.wait(
                    {key_task, status_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if status_task.done():
                    try:
                        status = status_task.result()
                    except aiohttp.ClientError:
                        await asyncio.sleep(1)
                        continue
                    app_state = status.state
                    if app_state == ApplicationState.ERROR:
                        raise Skip
                if key_task.done():
                    return key_task.result()
        finally:
            for task in (key_task, status_task):
                if task is not None and not task.done():
                    task.cancel()

    def done(self) -> None:
        """Advance to the next screen."""
        self.app.request_next_screen()

    def cancel(self) -> None:
        """Do nothing; the recovery-key screen has no back action."""
