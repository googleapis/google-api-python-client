#!/usr/bin/env python
# -*- coding: utf-8 -*-
#
# Copyright 2014 Google Inc. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Discovery document cache tests."""

import datetime
import os
import stat
import tempfile
import unittest
from unittest import mock

from googleapiclient.discovery_cache import (
    _CACHE_SUBDIR_PREFIX,
    DISCOVERY_DOC_MAX_AGE,
    _get_cache_directory,
)

try:
    from googleapiclient.discovery_cache.file_cache import Cache as FileCache
except ImportError:
    FileCache = None


class CacheDirectoryTest(unittest.TestCase):
    def test_cache_directory_is_private_and_contained(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("tempfile.gettempdir", return_value=tmp):
                cache_dir = _get_cache_directory()
            # The cache lives in a dedicated subdirectory, not directly under
            # the shared temporary directory with a predictable file name.
            self.assertEqual(os.path.dirname(cache_dir), tmp)
            self.assertTrue(os.path.isdir(cache_dir))
            if hasattr(os, "getuid"):
                info = os.stat(cache_dir)
                self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
                self.assertEqual(info.st_uid, os.getuid())

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX permission check")
    def test_rejects_symlinked_cache_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "attacker")
            os.mkdir(target)
            os.chmod(target, 0o755)
            link = os.path.join(tmp, _CACHE_SUBDIR_PREFIX + str(os.getuid()))
            os.symlink(target, link)
            with mock.patch("tempfile.gettempdir", return_value=tmp):
                with self.assertRaises(OSError):
                    _get_cache_directory()
            # The rejection must not have chmod'ed the symlink target along
            # the way: os.chmod follows symlinks.
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o755)

    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX permission check")
    def test_tightens_existing_group_readable_cache_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            existing = os.path.join(tmp, _CACHE_SUBDIR_PREFIX + str(os.getuid()))
            os.mkdir(existing, 0o755)
            os.chmod(existing, 0o755)
            with mock.patch("tempfile.gettempdir", return_value=tmp):
                cache_dir = _get_cache_directory()
            self.assertEqual(cache_dir, existing)
            self.assertEqual(stat.S_IMODE(os.stat(existing).st_mode), 0o700)


@unittest.skipIf(FileCache is None, "FileCache unavailable.")
class FileCacheTest(unittest.TestCase):
    @mock.patch(
        "googleapiclient.discovery_cache.file_cache.FILENAME",
        new="google-api-python-client-discovery-doc-tests.cache",
    )
    def test_expiration(self):
        def future_now():
            return datetime.datetime.now() + datetime.timedelta(
                seconds=DISCOVERY_DOC_MAX_AGE
            )

        mocked_datetime = mock.MagicMock()
        mocked_datetime.datetime.now.side_effect = future_now
        cache = FileCache(max_age=DISCOVERY_DOC_MAX_AGE)
        first_url = "url-1"
        first_url_content = "url-1-content"
        cache.set(first_url, first_url_content)

        # Make sure the content is cached.
        self.assertEqual(first_url_content, cache.get(first_url))

        # Simulate another `set` call in the future date.
        with mock.patch(
            "googleapiclient.discovery_cache.file_cache.datetime", new=mocked_datetime
        ):
            cache.set("url-2", "url-2-content")

        # Make sure the content is expired
        self.assertEqual(None, cache.get(first_url))
