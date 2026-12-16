# Copyright 2026 Canonical, Ltd.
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

from gettext import gettext as _

from subiquity.common.api.recoverable_error import RecoverableError


class StorageRecoverableError(RecoverableError):
    produce_crash_report = False


class StorageInvalidUsageError(StorageRecoverableError):
    """Exception to raise when a storage endpoint is not properly used."""

    code = "storage-invalid-usage"
    title = _("Invalid use of storage endpoint")


class StorageConstraintViolationError(StorageRecoverableError):
    """Exception to raise when a constraint is violated at runtime.
    Examples:
     - not enough space on the disk to create a partition
     - requesting a boot configuration that is not supported by the hardware
    """

    code = "storage-constraint-violated"
    title = _("Storage constraint violated")


class StorageNotFoundError(StorageRecoverableError):
    """Exception to raise when a storage entity declared in a request (e.g., a
    disk, a partition, ...) is not found in the model."""

    code = "storage-not-found"
    title = _("Storage entity not found")
