# Copyright 2026 Canonical, Ltd.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the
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
import unittest
from unittest import mock

import aiohttp

from subiquity.client.controllers.recovery_key import RecoveryKeyController
from subiquity.common.types import ApplicationState, ApplicationStatus
from subiquity.common.types.storage import CoreBootStatus
from subiquity.ui.views.recovery_key import RecoveryKeyView
from subiquitycore.tests.mocks import make_app
from subiquitycore.tuicontroller import Skip


def _status(state: ApplicationState) -> ApplicationStatus:
    return ApplicationStatus(
        state=state,
        confirming_tty="",
        error=None,
        nonreportable_error=None,
        cloud_init_ok=None,
        interactive=True,
        echo_syslog_id=None,
        log_syslog_id=None,
        event_syslog_id=None,
    )


def _core_boot_status(use_tpm: bool) -> CoreBootStatus:
    return CoreBootStatus(use_tpm=use_tpm, use_snapd_install_api=use_tpm)


def _async_return(value):
    async def coro(**kw):
        await asyncio.sleep(0)
        return value

    return coro


def _async_raise(exc: Exception):
    async def coro(**kw):
        await asyncio.sleep(0)
        raise exc

    return coro


def _async_sleep_forever():
    async def coro(**kw):
        await asyncio.sleep(1000)

    return coro


class TestRecoveryKeyController(unittest.IsolatedAsyncioTestCase):
    def _make_controller(self, interactive: bool = True) -> RecoveryKeyController:
        app = make_app()
        app.interactive = interactive
        app.client = mock.MagicMock()
        return RecoveryKeyController(app)

    async def test_non_tpm_skips(self):
        ctrler = self._make_controller()
        ctrler.app.client.storage.v2.core_boot_status.GET = _async_return(
            _core_boot_status(use_tpm=False)
        )
        with self.assertRaises(Skip):
            await ctrler.make_ui()

    async def test_non_interactive_skips(self):
        ctrler = self._make_controller(interactive=False)
        ctrler.app.client.storage.v2.core_boot_status.GET = _async_return(
            _core_boot_status(use_tpm=True)
        )
        with self.assertRaises(Skip):
            await ctrler.make_ui()

    async def test_tpm_key_resolves_shows_view(self):
        ctrler = self._make_controller()
        ctrler.app.client.storage.v2.core_boot_status.GET = _async_return(
            _core_boot_status(use_tpm=True)
        )
        key = "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG"
        ctrler.app.client.storage.v2.core_boot_recovery_key.GET = _async_return(key)
        ctrler.app.client.meta.status.GET = _async_return(
            _status(ApplicationState.RUNNING)
        )
        view = await ctrler.make_ui()
        self.assertIsInstance(view, RecoveryKeyView)
        self.assertEqual(view.recovery_key, key)
        # Initial focus is on the confirmation checkbox, not the (disabled)
        # Done button -- the user must tick it before Done enables.
        lb = view._w.original_widget.contents[0][0].original_widget
        self.assertIs(view.confirm_cb, lb.body[lb.focus_position])

    async def test_install_errors_during_wait_skips(self):
        ctrler = self._make_controller()
        ctrler.app.client.storage.v2.core_boot_status.GET = _async_return(
            _core_boot_status(use_tpm=True)
        )
        ctrler.app.client.storage.v2.core_boot_recovery_key.GET = _async_sleep_forever()
        ctrler.app.client.meta.status.GET = _async_return(
            _status(ApplicationState.ERROR)
        )
        with self.assertRaises(Skip):
            await ctrler.make_ui()

    async def test_done_before_key_resolves_does_not_hang(self):
        # Regression: when the install reaches DONE before the key fetch
        # completes, the status GET long-polls forever (DONE is terminal).
        # The loop must still notice the key resolving and return it.
        ctrler = self._make_controller()
        ctrler.app.client.storage.v2.core_boot_status.GET = _async_return(
            _core_boot_status(use_tpm=True)
        )
        ctrler.app.client.storage.v2.core_boot_recovery_key.GET = _async_return(
            "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG"
        )

        async def slow_status(**kw):
            # Simulate a long-poll that never returns (DONE, no state change).
            await asyncio.sleep(100)
            return _status(ApplicationState.DONE)

        ctrler.app.client.meta.status.GET = slow_status
        view = await ctrler.make_ui()
        self.assertIsInstance(view, RecoveryKeyView)
        self.assertEqual(view.recovery_key, "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG")

    async def test_fetch_failure_propagates(self):
        ctrler = self._make_controller()
        ctrler.app.client.storage.v2.core_boot_status.GET = _async_return(
            _core_boot_status(use_tpm=True)
        )
        ctrler.app.client.storage.v2.core_boot_recovery_key.GET = _async_raise(
            aiohttp.ClientError("boom")
        )
        ctrler.app.client.meta.status.GET = _async_return(
            _status(ApplicationState.RUNNING)
        )
        with self.assertRaises(aiohttp.ClientError):
            await ctrler.make_ui()

    def test_done_advances(self):
        ctrler = self._make_controller()
        ctrler.done()
        ctrler.app.request_next_screen.assert_called_once()

    def test_cancel_is_a_noop(self):
        ctrler = self._make_controller()
        ctrler.cancel()
        ctrler.app.request_prev_screen.assert_not_called()
