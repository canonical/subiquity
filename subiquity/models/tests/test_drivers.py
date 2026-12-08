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

import unittest

from subiquity.models.drivers import DriversModel
from subiquitycore.tests.parameterized import parameterized


class TestDriversModel(unittest.TestCase):
    @parameterized.expand(
        (
            # no components
            ([], ["nvidia-driver-510"], []),
            # no drivers detected
            (["nvidia-510-uda-ko", "nvidia-510-uda-user"], [], []),
            # missing user component
            (["nvidia-510-uda-ko"], ["nvidia-driver-510"], []),
            # missing ko component
            (["nvidia-510-uda-user"], ["nvidia-driver-510"], []),
            # mismatched component versions, nothing usable available
            (
                ["nvidia-2-uda-ko", "nvidia-1-uda-user"],
                ["nvidia-driver-999"],
                [],
            ),
            # match
            (
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
                ["nvidia-driver-510"],
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
            ),
            # match, open driver
            (
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
                ["nvidia-driver-510-open"],
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
            ),
            # match, server driver
            (
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
                ["nvidia-driver-510-server"],
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
            ),
            # match, open server driver
            (
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
                ["nvidia-driver-510-server-open"],
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
            ),
            # match, open server driver, erd
            (
                ["nvidia-510-erd-ko", "nvidia-510-erd-user"],
                ["nvidia-driver-510-server-open"],
                ["nvidia-510-erd-ko", "nvidia-510-erd-user"],
            ),
            # match, prefer uda over erd when both are available
            (
                [
                    "nvidia-510-erd-ko",
                    "nvidia-510-erd-user",
                    "nvidia-510-uda-ko",
                    "nvidia-510-uda-user",
                ],
                ["nvidia-driver-510-server-open"],
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
            ),
            # match, open ko only
            (
                ["nvidia-615-uda-open-ko", "nvidia-615-uda-user"],
                ["nvidia-driver-615-open"],
                ["nvidia-615-uda-open-ko", "nvidia-615-uda-user"],
            ),
            # match, open server driver, erd open ko only
            (
                ["nvidia-510-erd-open-ko", "nvidia-510-erd-user"],
                ["nvidia-driver-510-server-open"],
                ["nvidia-510-erd-open-ko", "nvidia-510-erd-user"],
            ),
            # match, closed driver recommended, only the open ko offered
            (
                ["nvidia-510-uda-open-ko", "nvidia-510-uda-user"],
                ["nvidia-driver-510"],
                ["nvidia-510-uda-open-ko", "nvidia-510-uda-user"],
            ),
            # match, prefer uda open over uda closed, open driver recommended
            (
                [
                    "nvidia-510-uda-ko",
                    "nvidia-510-uda-open-ko",
                    "nvidia-510-uda-user",
                ],
                ["nvidia-driver-510-open"],
                ["nvidia-510-uda-open-ko", "nvidia-510-uda-user"],
            ),
            # match, prefer uda open over uda closed, closed driver recommended
            (
                [
                    "nvidia-510-uda-ko",
                    "nvidia-510-uda-open-ko",
                    "nvidia-510-uda-user",
                ],
                ["nvidia-driver-510"],
                ["nvidia-510-uda-open-ko", "nvidia-510-uda-user"],
            ),
            # match, prefer erd open over erd closed
            (
                [
                    "nvidia-510-erd-ko",
                    "nvidia-510-erd-open-ko",
                    "nvidia-510-erd-user",
                ],
                ["nvidia-driver-510-server-open"],
                ["nvidia-510-erd-open-ko", "nvidia-510-erd-user"],
            ),
            # match, prefer uda closed over erd open
            (
                [
                    "nvidia-510-uda-ko",
                    "nvidia-510-uda-user",
                    "nvidia-510-erd-open-ko",
                    "nvidia-510-erd-user",
                ],
                ["nvidia-driver-510"],
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
            ),
            # prefer "newer" based on a reversed sort
            (
                [
                    "nvidia-1-uda-ko",
                    "nvidia-1-uda-user",
                    "nvidia-2-uda-ko",
                    "nvidia-2-uda-user",
                ],
                ["nvidia-driver-1", "nvidia-driver-2"],
                ["nvidia-2-uda-ko", "nvidia-2-uda-user"],
            ),
            (
                [
                    "nvidia-1-uda-ko",
                    "nvidia-1-uda-user",
                    "nvidia-2-uda-ko",
                    "nvidia-2-uda-user",
                ],
                ["nvidia-driver-2", "nvidia-driver-1"],
                ["nvidia-2-uda-ko", "nvidia-2-uda-user"],
            ),
            # prefer newer, even if closed
            (
                [
                    "nvidia-550-uda-open-ko",
                    "nvidia-550-uda-user",
                    "nvidia-580-uda-ko",
                    "nvidia-580-uda-user",
                ],
                ["nvidia-driver-580", "nvidia-driver-550-open"],
                ["nvidia-580-uda-ko", "nvidia-580-uda-user"],
            ),
            # wrong driver version
            (
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
                ["nvidia-driver-999"],
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
            ),
            # wrong driver version, erd
            (
                ["nvidia-510-erd-ko", "nvidia-510-erd-user"],
                ["nvidia-driver-999"],
                ["nvidia-510-erd-ko", "nvidia-510-erd-user"],
            ),
            # wrong driver version, open ko only
            (
                ["nvidia-510-uda-open-ko", "nvidia-510-uda-user"],
                ["nvidia-driver-999"],
                ["nvidia-510-uda-open-ko", "nvidia-510-uda-user"],
            ),
            # wrong driver version, prefer uda open over uda closed
            (
                [
                    "nvidia-510-uda-ko",
                    "nvidia-510-uda-open-ko",
                    "nvidia-510-uda-user",
                ],
                ["nvidia-driver-999"],
                ["nvidia-510-uda-open-ko", "nvidia-510-uda-user"],
            ),
            # wrong driver version, prefer erd open over erd closed
            (
                [
                    "nvidia-510-erd-ko",
                    "nvidia-510-erd-open-ko",
                    "nvidia-510-erd-user",
                ],
                ["nvidia-driver-999"],
                ["nvidia-510-erd-open-ko", "nvidia-510-erd-user"],
            ),
            # wrong driver version, prefer uda closed over erd open
            (
                [
                    "nvidia-510-uda-ko",
                    "nvidia-510-uda-user",
                    "nvidia-510-erd-open-ko",
                    "nvidia-510-erd-user",
                ],
                ["nvidia-driver-999"],
                ["nvidia-510-uda-ko", "nvidia-510-uda-user"],
            ),
            # open ko without the user component
            (
                ["nvidia-510-uda-open-ko"],
                ["nvidia-driver-510-open"],
                [],
            ),
            # wrong driver version, prefer newer closed over older open
            (
                [
                    "nvidia-550-uda-open-ko",
                    "nvidia-550-uda-user",
                    "nvidia-580-uda-ko",
                    "nvidia-580-uda-user",
                ],
                ["nvidia-driver-999"],
                ["nvidia-580-uda-ko", "nvidia-580-uda-user"],
            ),
            # wrong driver version, use newer
            (
                [
                    "nvidia-1-uda-ko",
                    "nvidia-2-uda-user",
                    "nvidia-2-uda-ko",
                    "nvidia-1-uda-user",
                ],
                ["nvidia-driver-999"],
                ["nvidia-2-uda-ko", "nvidia-2-uda-user"],
            ),
            # mismatched component versions, something usable available
            (
                ["nvidia-1-uda-ko", "nvidia-2-uda-ko", "nvidia-1-uda-user"],
                ["nvidia-driver-999"],
                ["nvidia-1-uda-ko", "nvidia-1-uda-user"],
            ),
            # branch mismatch
            (
                ["nvidia-1-uda-ko", "nvidia-1-erd-user"],
                ["nvidia-driver-999"],
                [],
            ),
            # branch mismatch, open ko
            (
                ["nvidia-510-uda-open-ko", "nvidia-510-erd-user"],
                ["nvidia-driver-510-open"],
                [],
            ),
        )
    )
    def test_matching_kernel_components(self, comps, drivers, expected):
        self.model = DriversModel()
        self.model.deb_drivers = drivers
        self.assertEqual(expected, self.model.matching_kernel_components(comps))
