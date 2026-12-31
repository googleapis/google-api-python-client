# Copyright 2026 Google LLC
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

"""Unit tests for googleapiclient.mimeparse."""

import unittest

from googleapiclient.mimeparse import best_match, parse_media_range


class MimeparseTests(unittest.TestCase):
    def test_parse_media_range_preserves_zero_quality(self):
        self.assertEqual(
            parse_media_range("text/html;q=0"), ("text", "html", {"q": "0"})
        )
        self.assertEqual(
            parse_media_range("text/html;q=0.0"), ("text", "html", {"q": "0.0"})
        )

    def test_best_match_respects_zero_quality(self):
        self.assertEqual(
            best_match(
                ["text/html", "application/json"],
                "text/html;q=0, application/json;q=0.5",
            ),
            "application/json",
        )

    def test_parse_media_range_defaults_invalid_quality_values(self):
        self.assertEqual(
            parse_media_range("text/html;q=nan"), ("text", "html", {"q": "1"})
        )
        self.assertEqual(
            parse_media_range("text/html;q=-0.5"), ("text", "html", {"q": "1"})
        )
        self.assertEqual(
            parse_media_range("text/html;q=1.5"), ("text", "html", {"q": "1"})
        )
        self.assertEqual(
            parse_media_range("text/html;q=abc"), ("text", "html", {"q": "1"})
        )
