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

from subiquitycore.context import Context, with_context
from subiquitycore.tests.mocks import make_app


class Thing:
    def __init__(self, context):
        self.context = context

    @with_context()
    def sync_method(self, posarg, *, context):
        return (posarg, context)

    @with_context()
    async def async_method(self, posarg, *, context):
        return (posarg, context)

    @with_context("op", description="operating on {target}")
    def method_with_posarg_desc(self, target, *, context):
        # return the context so tests can easily inspect it
        return context

    @with_context("op", description="operating on {target}")
    def method_with_kwarg_desc(self, *, target, context):
        # return the context so tests can easily inspect it
        return context


class TestWithContext(unittest.IsolatedAsyncioTestCase):
    """Before the fix, the wrappers produced by with_context only accepted
    keyword arguments and dropped positional arguments, so calling a
    decorated method with a positional argument raised TypeError.  These
    tests exercise the now-supported mixed positional/keyword calling
    convention."""

    def setUp(self):
        self.app = make_app()
        self.root = Context.new(self.app)
        self.thing = Thing(self.root)

    def test_sync_positional_arg(self):
        posarg, context = self.thing.sync_method("hello")
        self.assertEqual("hello", posarg)
        self.assertIs(self.root, context.parent)
        self.assertEqual("sync_method", context.name)

    async def test_async_positional_arg(self):
        posarg, context = await self.thing.async_method("world")
        self.assertEqual("world", posarg)
        self.assertIs(self.root, context.parent)
        self.assertEqual("async_method", context.name)

    def test_mixed_positional_and_keyword(self):
        posarg, context = self.thing.sync_method("hi", context=self.root)
        self.assertEqual("hi", posarg)
        self.assertIs(self.root, context.parent)
        self.assertEqual("sync_method", context.name)

    def test_positional_arg_in_description(self):
        context = self.thing.method_with_posarg_desc("hello")
        self.assertEqual("op", context.name)
        self.assertEqual("operating on hello", context.description)
        self.assertIs(self.root, context.parent)

    def test_keyword_arg_in_description(self):
        context = self.thing.method_with_kwarg_desc(target="b")
        self.assertEqual("op", context.name)
        self.assertEqual("operating on b", context.description)
        self.assertIs(self.root, context.parent)
