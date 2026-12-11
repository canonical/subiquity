# Copyright 2017 Canonical, Ltd.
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

from urwid import AttrMap, Button, Text


def _stylized_button(left, right, style):
    class Btn(Button):
        button_left = Text(left)
        button_right = Text(right)

    class StyleAttrMap(AttrMap):
        def __init__(self, label, on_press=None, user_arg=None):
            btn = Btn(label, on_press=on_press, user_data=user_arg)
            btn._w.contents[2] = (
                btn._w.contents[2][0],
                btn._w.options("given", len(right)),
            )
            super().__init__(btn, style + "_button", style + "_button focus")

    return StyleAttrMap


def action_button(style):
    return _stylized_button("[", "]", style)


_forward_rhs = "\N{BLACK RIGHT-POINTING SMALL TRIANGLE} ]"

menu_btn = _stylized_button("[", _forward_rhs, "menu")
forward_btn = _stylized_button("[", _forward_rhs, "done")

header_btn = action_button("frame")
danger_btn = action_button("danger")
other_btn = action_button("other")


def labeled_button(label: str, *, category: str):
    """Create a button factory with a default label.

    ``label`` is a message id (the untranslated English string) to be
    resolved via _() when a button is created without an explicit
    positional label. Mark it with N_() at the call site so xgettext
    extracts it:

        back_btn = labeled_button(N_("Back"), category="other")

    The button label is translated at creation time against the active
    language, not at import time.
    """

    def impl(*args, **kwargs):
        if not args:
            kwargs.setdefault("label", _(label))
        return action_button(category)(*args, **kwargs)

    return impl


back_btn = labeled_button(N_("Back"), category="other")
cancel_btn = labeled_button(N_("Cancel"), category="other")
reset_btn = labeled_button(N_("Reset"), category="other")

done_btn = labeled_button(N_("Done"), category="done")
ok_btn = labeled_button(N_("OK"), category="done")

delete_btn = labeled_button(N_("Delete"), category="danger")
