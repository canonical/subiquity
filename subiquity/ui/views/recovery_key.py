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

"""Display the TPM/FDE recovery key before reboot."""

import logging
from typing import TYPE_CHECKING

from urwid import CheckBox, LineBox, Text

from subiquitycore.ui.buttons import done_btn
from subiquitycore.ui.container import ListBox
from subiquitycore.ui.form import Toggleable
from subiquitycore.ui.utils import Color, rewrap, screen
from subiquitycore.view import BaseView

if TYPE_CHECKING:
    from subiquity.client.controllers.recovery_key import RecoveryKeyController

log = logging.getLogger("subiquity.ui.views.recovery_key")

danger_text = _("\N{WARNING SIGN} Do not lose this recovery key")

advice_text = _("""\
A recovery key was generated for your TPM-encrypted installation. You will need
to provide this recovery key if decryption fails during startup. Without the
key, you will lose access to all your data. Save it somewhere safe, such as a
password manager.""")

confirmation_label = _("I saved my recovery key somewhere safe")


class RecoveryKeyView(BaseView):
    """Display the TPM/FDE recovery key before reboot.

    The key is presented as read-only text and the user must confirm having
    recorded it before the Done button becomes enabled. The only way to
    leave the screen is through its button -- Esc is swallowed (BaseView
    swallows it when there is no overlay to remove and cancel() is a no-op)
    so the key cannot be accidentally lost from view.

    ┌────────────────────────────────────────────────────────────────────┐
    │                                                                    │
    │  ⚠ Do not lose this recovery key                                   │
    │                                                                    │
    │  A recovery key was generated for your TPM-encrypted installation. │
    │  You will need to provide this recovery key if decryption fails    │
    │  during startup. Without the key, you will lose access to all your │
    │  data. Save it somewhere safe, such as a password manager.         │
    │                                                                    │
    │  Recovery key:                                                     │
    │  ┌───────────────────────────────────────────────────────────────┐ │
    │  │               AAAA-BBBB-CCCC-DDDD-EEEE-FFFF-GGGG              │ │
    │  └───────────────────────────────────────────────────────────────┘ │
    │                                                                    │
    │  [ ] I saved my recovery key somewhere safe                        │
    │                                                                    │
    │                              [ Done ]                              │
    └────────────────────────────────────────────────────────────────────┘
    """

    title = _("Recovery key")

    def __init__(self, controller: "RecoveryKeyController", recovery_key: str) -> None:
        """Build the recovery-key screen for the given key."""
        self.controller = controller
        self.recovery_key = recovery_key

        self.done_btn = Toggleable(done_btn(_("Done"), on_press=self._done))
        self.done_btn.enabled = False
        self.confirm_cb = CheckBox(
            confirmation_label, on_state_change=self._confirm_changed
        )
        key_display = LineBox(Text(recovery_key, align="center"))
        rows = [
            Color.info_error(Text(danger_text)),
            Text(""),
            Text(rewrap(advice_text)),
            Text(""),
            Text(_("Recovery key:")),
            key_display,
            Text(""),
            self.confirm_cb,
        ]
        lb = ListBox(rows)
        lb.base_widget.focus_position = rows.index(self.confirm_cb)
        super().__init__(screen(lb, [self.done_btn], focus_buttons=False))

    def _confirm_changed(self, sender, new_state: bool) -> None:
        """Enable Done once the user has ticked the checkbox."""
        self.done_btn.enabled = new_state

    def _done(self, sender) -> None:
        """Advance to the Progress screen (and thus Reboot Now)."""
        self.controller.done()
