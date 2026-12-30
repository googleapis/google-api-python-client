#!/usr/bin/env python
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

"""Http tests

Unit tests for the googleapiclient.http.
"""
from __future__ import absolute_import

__author__ = "jcgregorio@google.com (Joe Gregorio)"

import importlib.util
import io
from io import FileIO

# Do not remove the httplib2 import
import json
import logging
import os
import pickle
import random
import socket
import ssl
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib

import google.api_core
import google.auth.compute_engine
import google.auth.credentials
import google_auth_httplib2
import httplib2
from parameterized import parameterized

try:
    from google.api_core import universe

    HAS_UNIVERSE = True
except ImportError:
    HAS_UNIVERSE = False

from googleapiclient import _universe
from googleapiclient import discovery as discovery_module
from googleapiclient import http as http_module
from googleapiclient.discovery import APICoreVersionError, build, build_from_document
from googleapiclient.errors import BatchError, HttpError, InvalidChunkSizeError
from googleapiclient.http import (
    DEFAULT_CHUNK_SIZE,
    MAX_URI_LENGTH,
    BatchHttpRequest,
    HttpMock,
    HttpMockSequence,
    HttpRequest,
    MediaFileUpload,
    MediaInMemoryUpload,
    MediaIoBaseDownload,
    MediaIoBaseUpload,
    MediaUpload,
    _StreamSlice,
    build_http,
    set_user_agent,
)
from googleapiclient.model import JsonModel


class MockCredentials:
    """Mock class for all Credentials objects."""

    def __init__(self, bearer_token, expired=False):
        super(MockCredentials, self).__init__()
        self._authorized = 0
        self._refreshed = 0
        self._applied = 0
        self._bearer_token = bearer_token
        self._access_token_expired = expired

    @property
    def access_token(self):
        return self._bearer_token

    @property
    def access_token_expired(self):
        return self._access_token_expired

    def authorize(self, http):
        self._authorized += 1

        request_orig = http.request

        # The closure that will replace 'httplib2.Http.request'.
        def new_request(
            uri,
            method="GET",
            body=None,
            headers=None,
            redirections=httplib2.DEFAULT_MAX_REDIRECTS,
            connection_type=None,
        ):
            # Modify the request headers to add the appropriate
            # Authorization header.
            if headers is None:
                headers = {}
            self.apply(headers)

            resp, content = request_orig(
                uri, method, body, headers, redirections, connection_type
            )

            return resp, content

        # Replace the request method with our own closure.
        http.request = new_request

        # Set credentials as a property of the request method.
        setattr(http.request, "credentials", self)

        return http

    def refresh(self, http):
        self._refreshed += 1

    def apply(self, headers):
        self._applied += 1
        headers["authorization"] = self._bearer_token + " " + str(self._refreshed)


class HttpMockWithErrors(object):
    def __init__(self, num_errors, success_json, success_data):
        self.num_errors = num_errors
        self.success_json = success_json
        self.success_data = success_data

    def request(self, *args, **kwargs):
        if not self.num_errors:
            return httplib2.Response(self.success_json), self.success_data
        elif self.num_errors == 5:
            ex = ConnectionResetError  # noqa: F821
        elif self.num_errors == 4:
            ex = httplib2.ServerNotFoundError()
        elif self.num_errors == 3:
            ex = OSError()
            ex.errno = socket.errno.EPIPE
        elif self.num_errors == 2:
            ex = ssl.SSLError()
        else:
            # Initialize the timeout error code to the platform's error code.
            try:
                # For Windows:
                ex = OSError()
                ex.errno = socket.errno.WSAETIMEDOUT
            except AttributeError:
                # For Linux/Mac:
                ex = socket.timeout()

        self.num_errors -= 1
        raise ex


class HttpMockWithNonRetriableErrors(object):
    def __init__(self, num_errors, success_json, success_data):
        self.num_errors = num_errors
        self.success_json = success_json
        self.success_data = success_data

    def request(self, *args, **kwargs):
        if not self.num_errors:
            return httplib2.Response(self.success_json), self.success_data
        else:
            self.num_errors -= 1
            ex = OSError()
            # set errno to a non-retriable value
            try:
                # For Windows:
                ex.errno = socket.errno.WSAEHOSTUNREACH
            except AttributeError:
                # For Linux/Mac:
                ex.errno = socket.errno.EHOSTUNREACH
            # Now raise the correct timeout error.
            raise ex


DATA_DIR = os.path.join(os.path.dirname(__file__), "data")


def datafile(filename):
    return os.path.join(DATA_DIR, filename)


def _postproc_none(*kwargs):
    pass


class TestUserAgent(unittest.TestCase):
    def test_set_user_agent(self):
        http = HttpMockSequence([({"status": "200"}, "echo_request_headers")])

        http = set_user_agent(http, "my_app/5.5")
        resp, content = http.request("http://example.com")
        self.assertEqual("my_app/5.5", content["user-agent"])

    def test_set_user_agent_nested(self):
        http = HttpMockSequence([({"status": "200"}, "echo_request_headers")])

        http = set_user_agent(http, "my_app/5.5")
        http = set_user_agent(http, "my_library/0.1")
        resp, content = http.request("http://example.com")
        self.assertEqual("my_app/5.5 my_library/0.1", content["user-agent"])


class TestMediaUpload(unittest.TestCase):
    def test_media_file_upload_closes_fd_in___del__(self):
        file_desc = mock.Mock(spec=io.TextIOWrapper)
        opener = mock.mock_open(file_desc)
        with mock.patch("builtins.open", return_value=opener):
            upload = MediaFileUpload(datafile("test_close"), mimetype="text/plain")
        self.assertIs(upload.stream(), file_desc)
        del upload
        file_desc.close.assert_called_once_with()

    def test_media_file_upload_mimetype_detection(self):
        upload = MediaFileUpload(datafile("small.png"))
        self.assertEqual("image/png", upload.mimetype())

        upload = MediaFileUpload(datafile("empty"))
        self.assertEqual("application/octet-stream", upload.mimetype())

    def test_media_file_upload_to_from_json(self):
        upload = MediaFileUpload(datafile("small.png"), chunksize=500, resumable=True)
        self.assertEqual("image/png", upload.mimetype())
        self.assertEqual(190, upload.size())
        self.assertEqual(True, upload.resumable())
        self.assertEqual(500, upload.chunksize())
        self.assertEqual(b"PNG", upload.getbytes(1, 3))

        json = upload.to_json()
        new_upload = MediaUpload.new_from_json(json)

        self.assertEqual("image/png", new_upload.mimetype())
        self.assertEqual(190, new_upload.size())
        self.assertEqual(True, new_upload.resumable())
        self.assertEqual(500, new_upload.chunksize())
        self.assertEqual(b"PNG", new_upload.getbytes(1, 3))

    def test_media_file_upload_raises_on_file_not_found(self):
        with self.assertRaises(FileNotFoundError):
            MediaFileUpload(datafile("missing.png"))

    def test_media_file_upload_raises_on_invalid_chunksize(self):
        self.assertRaises(
            InvalidChunkSizeError,
            MediaFileUpload,
            datafile("small.png"),
            mimetype="image/png",
            chunksize=-2,
            resumable=True,
        )

    def test_media_inmemory_upload(self):
        media = MediaInMemoryUpload(
            b"abcdef", mimetype="text/plain", chunksize=10, resumable=True
        )
        self.assertEqual("text/plain", media.mimetype())
        self.assertEqual(10, media.chunksize())
        self.assertTrue(media.resumable())
        self.assertEqual(b"bc", media.getbytes(1, 2))
        self.assertEqual(6, media.size())

    def test_http_request_to_from_json(self):
        http = build_http()
        media_upload = MediaFileUpload(
            datafile("small.png"), chunksize=500, resumable=True
        )
        req = HttpRequest(
            http,
            _postproc_none,
            "http://example.com",
            method="POST",
            body="{}",
            headers={"content-type": 'multipart/related; boundary="---flubber"'},
            methodId="foo",
            resumable=media_upload,
        )

        json = req.to_json()
        new_req = HttpRequest.from_json(json, http, _postproc_none)

        self.assertEqual(
            {"content-type": 'multipart/related; boundary="---flubber"'},
            new_req.headers,
        )
        self.assertEqual("http://example.com", new_req.uri)
        self.assertEqual("{}", new_req.body)
        self.assertEqual(http, new_req.http)
        self.assertEqual(media_upload.to_json(), new_req.resumable.to_json())

        self.assertEqual(random.random, new_req._rand)
        self.assertEqual(time.sleep, new_req._sleep)


class TestMediaIoBaseUpload(unittest.TestCase):
    def test_media_io_base_upload_from_file_io(self):
        fd = FileIO(datafile("small.png"), "r")
        upload = MediaIoBaseUpload(
            fd=fd, mimetype="image/png", chunksize=500, resumable=True
        )
        self.assertEqual("image/png", upload.mimetype())
        self.assertEqual(190, upload.size())
        self.assertEqual(True, upload.resumable())
        self.assertEqual(500, upload.chunksize())
        self.assertEqual(b"PNG", upload.getbytes(1, 3))

    def test_media_io_base_upload_from_file_object(self):
        f = open(datafile("small.png"), "rb")
        upload = MediaIoBaseUpload(
            fd=f, mimetype="image/png", chunksize=500, resumable=True
        )
        self.assertEqual("image/png", upload.mimetype())
        self.assertEqual(190, upload.size())
        self.assertEqual(True, upload.resumable())
        self.assertEqual(500, upload.chunksize())
        self.assertEqual(b"PNG", upload.getbytes(1, 3))
        f.close()

    def test_media_io_base_upload_serializable(self):
        f = open(datafile("small.png"), "rb")
        upload = MediaIoBaseUpload(fd=f, mimetype="image/png")

        try:
            json = upload.to_json()
            self.fail("MediaIoBaseUpload should not be serializable.")
        except NotImplementedError:
            pass

    def test_media_io_base_upload_from_bytes(self):
        f = open(datafile("small.png"), "rb")
        fd = io.BytesIO(f.read())
        upload = MediaIoBaseUpload(
            fd=fd, mimetype="image/png", chunksize=500, resumable=True
        )
        self.assertEqual("image/png", upload.mimetype())
        self.assertEqual(190, upload.size())
        self.assertEqual(True, upload.resumable())
        self.assertEqual(500, upload.chunksize())
        self.assertEqual(b"PNG", upload.getbytes(1, 3))

    def test_media_io_base_upload_raises_on_invalid_chunksize(self):
        f = open(datafile("small.png"), "rb")
        fd = io.BytesIO(f.read())
        self.assertRaises(
            InvalidChunkSizeError,
            MediaIoBaseUpload,
            fd,
            "image/png",
            chunksize=-2,
            resumable=True,
        )

    def test_media_io_base_upload_streamable(self):
        fd = io.BytesIO(b"stuff")
        upload = MediaIoBaseUpload(
            fd=fd, mimetype="image/png", chunksize=500, resumable=True
        )
        self.assertEqual(True, upload.has_stream())
        self.assertEqual(fd, upload.stream())

    def test_media_io_base_next_chunk_retries(self):
        f = open(datafile("small.png"), "rb")
        fd = io.BytesIO(f.read())
        upload = MediaIoBaseUpload(
            fd=fd, mimetype="image/png", chunksize=500, resumable=True
        )

        # Simulate errors for both the request that creates the resumable upload
        # and the upload itself.
        http = HttpMockSequence(
            [
                ({"status": "500"}, ""),
                ({"status": "500"}, ""),
                ({"status": "503"}, ""),
                ({"status": "200", "location": "location"}, ""),
                ({"status": "403"}, USER_RATE_LIMIT_EXCEEDED_RESPONSE_NO_STATUS),
                ({"status": "403"}, RATE_LIMIT_EXCEEDED_RESPONSE),
                ({"status": "429"}, ""),
                ({"status": "200"}, "{}"),
            ]
        )

        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/upload/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http, model.response, uri, method=method, headers={}, resumable=upload
        )

        sleeptimes = []
        request._sleep = lambda x: sleeptimes.append(x)
        request._rand = lambda: 10

        request.execute(num_retries=3)
        self.assertEqual([20, 40, 80, 20, 40, 80], sleeptimes)

    def test_media_io_base_next_chunk_no_retry_403_not_configured(self):
        fd = io.BytesIO(b"i am png")
        upload = MediaIoBaseUpload(
            fd=fd, mimetype="image/png", chunksize=500, resumable=True
        )

        http = HttpMockSequence(
            [({"status": "403"}, NOT_CONFIGURED_RESPONSE), ({"status": "200"}, "{}")]
        )

        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/upload/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http, model.response, uri, method=method, headers={}, resumable=upload
        )

        request._rand = lambda: 1.0
        request._sleep = mock.MagicMock()

        with self.assertRaises(HttpError):
            request.execute(num_retries=3)
        request._sleep.assert_not_called()

    def test_media_io_base_empty_file(self):
        fd = io.BytesIO()
        upload = MediaIoBaseUpload(
            fd=fd, mimetype="image/png", chunksize=500, resumable=True
        )

        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "location": "https://www.googleapis.com/someapi/v1/upload?foo=bar",
                    },
                    "{}",
                ),
                (
                    {
                        "status": "200",
                        "location": "https://www.googleapis.com/someapi/v1/upload?foo=bar",
                    },
                    "{}",
                ),
            ]
        )

        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/upload/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http, model.response, uri, method=method, headers={}, resumable=upload
        )

        request.execute()

        # Check that "Content-Range" header is not set in the PUT request
        self.assertTrue("Content-Range" not in http.request_sequence[-1][-1])
        self.assertEqual("0", http.request_sequence[-1][-1]["Content-Length"])


class TestMediaIoBaseDownload(unittest.TestCase):
    def setUp(self):
        http = HttpMock(datafile("zoo.json"), {"status": "200"})
        zoo = build("zoo", "v1", http=http, static_discovery=False)
        self.request = zoo.animals().get_media(name="Lion")
        self.fd = io.BytesIO()

    def test_download_completes_short_writes_across_chunks(self):
        class ShortWriter(io.BytesIO):
            def write(self, data):
                if not isinstance(data, bytes):
                    raise TypeError("this writer only accepts bytes")
                return super().write(data[:2])

        output = ShortWriter()
        self.request.http = HttpMockSequence(
            [
                ({"status": "206", "content-range": "bytes 0-6/10"}, b"abcdefg"),
                ({"status": "206", "content-range": "bytes 7-9/10"}, b"hij"),
            ]
        )
        download = MediaIoBaseDownload(output, self.request, chunksize=7)
        progress, done = download.next_chunk()
        self.assertFalse(done)
        self.assertEqual(output.getvalue(), b"abcdefg")
        self.assertEqual(progress.resumable_progress, 7)
        progress, done = download.next_chunk()
        self.assertTrue(done)
        self.assertEqual(progress.progress(), 1.0)
        self.assertEqual(output.getvalue(), b"abcdefghij")

    @parameterized.expand([(0,), (-1,), (4,), (None,)])
    def test_download_does_not_count_unwritten_bytes(self, count):
        output = mock.Mock(spec=io.RawIOBase)
        output.write.side_effect = [2, count]
        self.request.http = HttpMockSequence(
            [({"status": "206", "content-range": "bytes 0-4/5"}, b"abcde")]
        )
        download = MediaIoBaseDownload(output, self.request, chunksize=5)
        with self.assertRaises(OSError):
            download.next_chunk()
        self.assertEqual(download._progress, 2)
        self.assertFalse(download._done)
        self.assertEqual(output.write.call_count, 2)

    @parameterized.expand(
        [
            ([2, OSError("disk full"), 3], OSError),
            ([BlockingIOError(11, "would block", 2), 3], BlockingIOError),
            ([2, BlockingIOError(11, "would block"), 3], BlockingIOError),
        ]
    )
    def test_download_retries_from_the_first_unwritten_byte(self, writes, error):
        output = mock.Mock(spec=io.RawIOBase)
        output.write.side_effect = writes
        self.request.http = HttpMockSequence(
            [
                ({"status": "206", "content-range": "bytes 0-4/5"}, b"abcde"),
                ({"status": "206", "content-range": "bytes 2-4/5"}, b"cde"),
            ]
        )
        download = MediaIoBaseDownload(output, self.request, chunksize=5)
        with self.assertRaises(error):
            download.next_chunk()
        progress, done = download.next_chunk()
        self.assertTrue(done)
        self.assertEqual(progress.resumable_progress, 5)
        self.assertEqual(
            self.request.http.request_sequence[-1][-1]["range"], "bytes=2-6"
        )

    def test_download_raw_stream_would_block_before_writing(self):
        output = mock.Mock(spec=io.RawIOBase)
        output.write.return_value = None
        self.request.http = HttpMockSequence(
            [({"status": "200", "content-length": "3"}, b"abc")]
        )
        download = MediaIoBaseDownload(output, self.request, chunksize=3)
        with self.assertRaises(BlockingIOError):
            download.next_chunk()
        self.assertEqual(download._progress, 0)

    def test_download_supports_writers_without_a_byte_count(self):
        output = mock.Mock()
        output.write.return_value = None
        self.request.http = HttpMockSequence(
            [({"status": "200", "content-length": "3"}, b"abc")]
        )
        download = MediaIoBaseDownload(output, self.request, chunksize=3)
        progress, done = download.next_chunk()
        output.write.assert_called_once_with(b"abc")
        self.assertTrue(done)
        self.assertEqual(progress.resumable_progress, 3)

    def test_media_io_base_download(self):
        self.request.http = HttpMockSequence(
            [
                ({"status": "200", "content-range": "0-2/5"}, b"123"),
                ({"status": "200", "content-range": "3-4/5"}, b"45"),
            ]
        )
        self.assertEqual(True, self.request.http.follow_redirects)

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        self.assertEqual(self.fd, download._fd)
        self.assertEqual(3, download._chunksize)
        self.assertEqual(0, download._progress)
        self.assertEqual(None, download._total_size)
        self.assertEqual(False, download._done)
        self.assertEqual(self.request.uri, download._uri)

        status, done = download.next_chunk()

        self.assertEqual(self.fd.getvalue(), b"123")
        self.assertEqual(False, done)
        self.assertEqual(3, download._progress)
        self.assertEqual(5, download._total_size)
        self.assertEqual(3, status.resumable_progress)

        status, done = download.next_chunk()

        self.assertEqual(self.fd.getvalue(), b"12345")
        self.assertEqual(True, done)
        self.assertEqual(5, download._progress)
        self.assertEqual(5, download._total_size)

    def test_media_io_base_download_range_request_header(self):
        self.request.http = HttpMockSequence(
            [
                (
                    {"status": "200", "content-range": "0-2/5"},
                    "echo_request_headers_as_json",
                ),
            ]
        )

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        status, done = download.next_chunk()
        result = json.loads(self.fd.getvalue().decode("utf-8"))

        self.assertEqual(result.get("range"), "bytes=0-2")

    def test_media_io_base_download_custom_request_headers(self):
        self.request.http = HttpMockSequence(
            [
                (
                    {"status": "200", "content-range": "0-2/5"},
                    "echo_request_headers_as_json",
                ),
                (
                    {"status": "200", "content-range": "3-4/5"},
                    "echo_request_headers_as_json",
                ),
            ]
        )
        self.assertEqual(True, self.request.http.follow_redirects)

        self.request.headers["Cache-Control"] = "no-store"

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        self.assertEqual(download._headers.get("Cache-Control"), "no-store")

        status, done = download.next_chunk()

        result = json.loads(self.fd.getvalue().decode("utf-8"))

        # assert that that the header we added to the original request is
        # sent up to the server on each call to next_chunk

        self.assertEqual(result.get("Cache-Control"), "no-store")

        download._fd = self.fd = io.BytesIO()
        status, done = download.next_chunk()

        result = json.loads(self.fd.getvalue().decode("utf-8"))
        self.assertEqual(result.get("Cache-Control"), "no-store")

    def test_media_io_base_download_handle_redirects(self):
        self.request.http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-location": "https://secure.example.net/lion",
                    },
                    b"",
                ),
                ({"status": "200", "content-range": "0-2/5"}, b"abc"),
            ]
        )

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        status, done = download.next_chunk()

        self.assertEqual("https://secure.example.net/lion", download._uri)

    def test_media_io_base_download_handle_4xx(self):
        self.request.http = HttpMockSequence([({"status": "400"}, "")])

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        try:
            status, done = download.next_chunk()
            self.fail("Should raise an exception")
        except HttpError:
            pass

        # Even after raising an exception we can pick up where we left off.
        self.request.http = HttpMockSequence(
            [({"status": "200", "content-range": "0-2/5"}, b"123")]
        )

        status, done = download.next_chunk()

        self.assertEqual(self.fd.getvalue(), b"123")

    def test_media_io_base_download_retries_connection_errors(self):
        self.request.http = HttpMockWithErrors(
            5, {"status": "200", "content-range": "0-2/3"}, b"123"
        )

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)
        download._sleep = lambda _x: 0  # do nothing
        download._rand = lambda: 10

        status, done = download.next_chunk(num_retries=5)

        self.assertEqual(self.fd.getvalue(), b"123")
        self.assertEqual(True, done)

    def test_media_io_base_download_retries_5xx(self):
        self.request.http = HttpMockSequence(
            [
                ({"status": "500"}, ""),
                ({"status": "500"}, ""),
                ({"status": "500"}, ""),
                ({"status": "200", "content-range": "0-2/5"}, b"123"),
                ({"status": "503"}, ""),
                ({"status": "503"}, ""),
                ({"status": "503"}, ""),
                ({"status": "200", "content-range": "3-4/5"}, b"45"),
            ]
        )

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        self.assertEqual(self.fd, download._fd)
        self.assertEqual(3, download._chunksize)
        self.assertEqual(0, download._progress)
        self.assertEqual(None, download._total_size)
        self.assertEqual(False, download._done)
        self.assertEqual(self.request.uri, download._uri)

        # Set time.sleep and random.random stubs.
        sleeptimes = []
        download._sleep = lambda x: sleeptimes.append(x)
        download._rand = lambda: 10

        status, done = download.next_chunk(num_retries=3)

        # Check for exponential backoff using the rand function above.
        self.assertEqual([20, 40, 80], sleeptimes)

        self.assertEqual(self.fd.getvalue(), b"123")
        self.assertEqual(False, done)
        self.assertEqual(3, download._progress)
        self.assertEqual(5, download._total_size)
        self.assertEqual(3, status.resumable_progress)

        # Reset time.sleep stub.
        del sleeptimes[0 : len(sleeptimes)]

        status, done = download.next_chunk(num_retries=3)

        # Check for exponential backoff using the rand function above.
        self.assertEqual([20, 40, 80], sleeptimes)

        self.assertEqual(self.fd.getvalue(), b"12345")
        self.assertEqual(True, done)
        self.assertEqual(5, download._progress)
        self.assertEqual(5, download._total_size)

    def test_media_io_base_download_empty_file(self):
        self.request.http = HttpMockSequence(
            [({"status": "200", "content-range": "0-0/0"}, b"")]
        )

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        self.assertEqual(self.fd, download._fd)
        self.assertEqual(0, download._progress)
        self.assertEqual(None, download._total_size)
        self.assertEqual(False, download._done)
        self.assertEqual(self.request.uri, download._uri)

        status, done = download.next_chunk()

        self.assertEqual(True, done)
        self.assertEqual(0, download._progress)
        self.assertEqual(0, download._total_size)
        self.assertEqual(0, status.progress())

    def test_media_io_base_download_empty_file_416_response(self):
        self.request.http = HttpMockSequence(
            [({"status": "416", "content-range": "0-0/0"}, b"")]
        )

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        self.assertEqual(self.fd, download._fd)
        self.assertEqual(0, download._progress)
        self.assertEqual(None, download._total_size)
        self.assertEqual(False, download._done)
        self.assertEqual(self.request.uri, download._uri)

        status, done = download.next_chunk()

        self.assertEqual(True, done)
        self.assertEqual(0, download._progress)
        self.assertEqual(0, download._total_size)
        self.assertEqual(0, status.progress())

    def test_media_io_base_download_unknown_media_size(self):
        self.request.http = HttpMockSequence([({"status": "200"}, b"123")])

        download = MediaIoBaseDownload(fd=self.fd, request=self.request, chunksize=3)

        self.assertEqual(self.fd, download._fd)
        self.assertEqual(0, download._progress)
        self.assertEqual(None, download._total_size)
        self.assertEqual(False, download._done)
        self.assertEqual(self.request.uri, download._uri)

        status, done = download.next_chunk()

        self.assertEqual(self.fd.getvalue(), b"123")
        self.assertEqual(True, done)
        self.assertEqual(3, download._progress)
        self.assertEqual(None, download._total_size)
        self.assertEqual(0, status.progress())


EXPECTED = """POST /someapi/v1/collection/?foo=bar HTTP/1.1
Content-Type: application/json
MIME-Version: 1.0
Host: www.googleapis.com
content-length: 2\r\n\r\n{}"""


NO_BODY_EXPECTED = """POST /someapi/v1/collection/?foo=bar HTTP/1.1
Content-Type: application/json
MIME-Version: 1.0
Host: www.googleapis.com
content-length: 0\r\n\r\n"""

NO_BODY_EXPECTED_GET = """GET /someapi/v1/collection/?foo=bar HTTP/1.1
Content-Type: application/json
MIME-Version: 1.0
Host: www.googleapis.com\r\n\r\n"""


RESPONSE = """HTTP/1.1 200 OK
Content-Type: application/json
Content-Length: 14
ETag: "etag/pony"\r\n\r\n{"answer": 42}"""


BATCH_RESPONSE = b"""--batch_foobarbaz
Content-Type: application/http
Content-Transfer-Encoding: binary
Content-ID: <randomness + 1>

HTTP/1.1 200 OK
Content-Type: application/json
Content-Length: 14
ETag: "etag/pony"\r\n\r\n{"foo": 42}

--batch_foobarbaz
Content-Type: application/http
Content-Transfer-Encoding: binary
Content-ID: <randomness + 2>

HTTP/1.1 200 OK
Content-Type: application/json
Content-Length: 14
ETag: "etag/sheep"\r\n\r\n{"baz": "qux"}
--batch_foobarbaz--"""


BATCH_ERROR_RESPONSE = b"""--batch_foobarbaz
Content-Type: application/http
Content-Transfer-Encoding: binary
Content-ID: <randomness + 1>

HTTP/1.1 200 OK
Content-Type: application/json
Content-Length: 14
ETag: "etag/pony"\r\n\r\n{"foo": 42}

--batch_foobarbaz
Content-Type: application/http
Content-Transfer-Encoding: binary
Content-ID: <randomness + 2>

HTTP/1.1 403 Access Not Configured
Content-Type: application/json
Content-Length: 245
ETag: "etag/sheep"\r\n\r\n{
 "error": {
  "errors": [
   {
    "domain": "usageLimits",
    "reason": "accessNotConfigured",
    "message": "Access Not Configured",
    "debugInfo": "QuotaState: BLOCKED"
   }
  ],
  "code": 403,
  "message": "Access Not Configured"
 }
}

--batch_foobarbaz--"""


BATCH_RESPONSE_WITH_401 = b"""--batch_foobarbaz
Content-Type: application/http
Content-Transfer-Encoding: binary
Content-ID: <randomness + 1>

HTTP/1.1 401 Authorization Required
Content-Type: application/json
Content-Length: 14
ETag: "etag/pony"\r\n\r\n{"error": {"message":
  "Authorizaton failed."}}

--batch_foobarbaz
Content-Type: application/http
Content-Transfer-Encoding: binary
Content-ID: <randomness + 2>

HTTP/1.1 200 OK
Content-Type: application/json
Content-Length: 14
ETag: "etag/sheep"\r\n\r\n{"baz": "qux"}
--batch_foobarbaz--"""


BATCH_SINGLE_RESPONSE = b"""--batch_foobarbaz
Content-Type: application/http
Content-Transfer-Encoding: binary
Content-ID: <randomness + 1>

HTTP/1.1 200 OK
Content-Type: application/json
Content-Length: 14
ETag: "etag/pony"\r\n\r\n{"foo": 42}
--batch_foobarbaz--"""


USER_RATE_LIMIT_EXCEEDED_RESPONSE_NO_STATUS = """{
 "error": {
  "errors": [
   {
    "domain": "usageLimits",
    "reason": "userRateLimitExceeded",
    "message": "User Rate Limit Exceeded"
   }
  ],
  "code": 403,
  "message": "User Rate Limit Exceeded"
 }
}"""

USER_RATE_LIMIT_EXCEEDED_RESPONSE_WITH_STATUS = """{
 "error": {
  "errors": [
   {
    "domain": "usageLimits",
    "reason": "userRateLimitExceeded",
    "message": "User Rate Limit Exceeded"
   }
  ],
  "code": 403,
  "message": "User Rate Limit Exceeded",
  "status": "PERMISSION_DENIED"
 }
}"""

RATE_LIMIT_EXCEEDED_RESPONSE = """{
 "error": {
  "errors": [
   {
    "domain": "usageLimits",
    "reason": "rateLimitExceeded",
    "message": "Rate Limit Exceeded"
   }
  ],
  "code": 403,
  "message": "Rate Limit Exceeded"
 }
}"""


NOT_CONFIGURED_RESPONSE = """{
 "error": {
  "errors": [
   {
    "domain": "usageLimits",
    "reason": "accessNotConfigured",
    "message": "Access Not Configured"
   }
  ],
  "code": 403,
  "message": "Access Not Configured"
 }
}"""

LIST_NOT_CONFIGURED_RESPONSE = """[
 "error": {
  "errors": [
   {
    "domain": "usageLimits",
    "reason": "accessNotConfigured",
    "message": "Access Not Configured"
   }
  ],
  "code": 403,
  "message": "Access Not Configured"
 }
]"""


class Callbacks(object):
    def __init__(self):
        self.responses = {}
        self.exceptions = {}

    def f(self, request_id, response, exception):
        self.responses[request_id] = response
        self.exceptions[request_id] = exception


class TestHttpRequest(unittest.TestCase):
    def test_unicode(self):
        http = HttpMock(datafile("zoo.json"), headers={"status": "200"})
        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/collection/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http,
            model.response,
            uri,
            method=method,
            body="{}",
            headers={"content-type": "application/json"},
        )
        request.execute()
        self.assertEqual(uri, http.uri)
        self.assertEqual(str, type(http.uri))
        self.assertEqual(method, http.method)
        self.assertEqual(str, type(http.method))

    def test_empty_content_type(self):
        """Test for #284"""
        http = HttpMock(None, headers={"status": 200})
        uri = "https://www.googleapis.com/someapi/v1/upload/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http, _postproc_none, uri, method=method, headers={"content-type": ""}
        )
        request.execute()
        self.assertEqual("", http.headers.get("content-type"))

    def test_no_retry_connection_errors(self):
        model = JsonModel()
        request = HttpRequest(
            HttpMockWithNonRetriableErrors(1, {"status": "200"}, '{"foo": "bar"}'),
            model.response,
            "https://www.example.com/json_api_endpoint",
        )
        request._sleep = lambda _x: 0  # do nothing
        request._rand = lambda: 10
        with self.assertRaises(OSError):
            response = request.execute(num_retries=3)

    def test_retry_connection_errors_non_resumable(self):
        model = JsonModel()
        request = HttpRequest(
            HttpMockWithErrors(5, {"status": "200"}, '{"foo": "bar"}'),
            model.response,
            "https://www.example.com/json_api_endpoint",
        )
        request._sleep = lambda _x: 0  # do nothing
        request._rand = lambda: 10
        response = request.execute(num_retries=5)
        self.assertEqual({"foo": "bar"}, response)

    def test_retry_connection_errors_resumable(self):
        with open(datafile("small.png"), "rb") as small_png_file:
            small_png_fd = io.BytesIO(small_png_file.read())
        upload = MediaIoBaseUpload(
            fd=small_png_fd, mimetype="image/png", chunksize=500, resumable=True
        )
        model = JsonModel()

        request = HttpRequest(
            HttpMockWithErrors(
                5, {"status": "200", "location": "location"}, '{"foo": "bar"}'
            ),
            model.response,
            "https://www.example.com/file_upload",
            method="POST",
            resumable=upload,
        )
        request._sleep = lambda _x: 0  # do nothing
        request._rand = lambda: 10
        response = request.execute(num_retries=5)
        self.assertEqual({"foo": "bar"}, response)

    def test_retry(self):
        num_retries = 6
        resp_seq = [({"status": "500"}, "")] * (num_retries - 4)
        resp_seq.append(({"status": "403"}, RATE_LIMIT_EXCEEDED_RESPONSE))
        resp_seq.append(
            ({"status": "403"}, USER_RATE_LIMIT_EXCEEDED_RESPONSE_NO_STATUS)
        )
        resp_seq.append(
            ({"status": "403"}, USER_RATE_LIMIT_EXCEEDED_RESPONSE_WITH_STATUS)
        )
        resp_seq.append(({"status": "429"}, ""))
        resp_seq.append(({"status": "200"}, "{}"))

        http = HttpMockSequence(resp_seq)
        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/collection/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http,
            model.response,
            uri,
            method=method,
            body="{}",
            headers={"content-type": "application/json"},
        )

        sleeptimes = []
        request._sleep = lambda x: sleeptimes.append(x)
        request._rand = lambda: 10

        request.execute(num_retries=num_retries)

        self.assertEqual(num_retries, len(sleeptimes))
        for retry_num in range(num_retries):
            self.assertEqual(10 * 2 ** (retry_num + 1), sleeptimes[retry_num])

    def test_no_retry_succeeds(self):
        num_retries = 5
        resp_seq = [({"status": "200"}, "{}")] * (num_retries)

        http = HttpMockSequence(resp_seq)
        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/collection/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http,
            model.response,
            uri,
            method=method,
            body="{}",
            headers={"content-type": "application/json"},
        )

        sleeptimes = []
        request._sleep = lambda x: sleeptimes.append(x)
        request._rand = lambda: 10

        request.execute(num_retries=num_retries)

        self.assertEqual(0, len(sleeptimes))

    def test_no_retry_fails_fast(self):
        http = HttpMockSequence([({"status": "500"}, ""), ({"status": "200"}, "{}")])
        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/collection/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http,
            model.response,
            uri,
            method=method,
            body="{}",
            headers={"content-type": "application/json"},
        )

        request._rand = lambda: 1.0
        request._sleep = mock.MagicMock()

        with self.assertRaises(HttpError):
            request.execute()
        request._sleep.assert_not_called()

    def test_no_retry_403_not_configured_fails_fast(self):
        http = HttpMockSequence(
            [({"status": "403"}, NOT_CONFIGURED_RESPONSE), ({"status": "200"}, "{}")]
        )
        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/collection/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http,
            model.response,
            uri,
            method=method,
            body="{}",
            headers={"content-type": "application/json"},
        )

        request._rand = lambda: 1.0
        request._sleep = mock.MagicMock()

        with self.assertRaises(HttpError):
            request.execute()
        request._sleep.assert_not_called()

    def test_no_retry_403_fails_fast(self):
        http = HttpMockSequence([({"status": "403"}, ""), ({"status": "200"}, "{}")])
        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/collection/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http,
            model.response,
            uri,
            method=method,
            body="{}",
            headers={"content-type": "application/json"},
        )

        request._rand = lambda: 1.0
        request._sleep = mock.MagicMock()

        with self.assertRaises(HttpError):
            request.execute()
        request._sleep.assert_not_called()

    def test_no_retry_401_fails_fast(self):
        http = HttpMockSequence([({"status": "401"}, ""), ({"status": "200"}, "{}")])
        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/collection/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http,
            model.response,
            uri,
            method=method,
            body="{}",
            headers={"content-type": "application/json"},
        )

        request._rand = lambda: 1.0
        request._sleep = mock.MagicMock()

        with self.assertRaises(HttpError):
            request.execute()
        request._sleep.assert_not_called()

    def test_no_retry_403_list_fails(self):
        http = HttpMockSequence(
            [
                ({"status": "403"}, LIST_NOT_CONFIGURED_RESPONSE),
                ({"status": "200"}, "{}"),
            ]
        )
        model = JsonModel()
        uri = "https://www.googleapis.com/someapi/v1/collection/?foo=bar"
        method = "POST"
        request = HttpRequest(
            http,
            model.response,
            uri,
            method=method,
            body="{}",
            headers={"content-type": "application/json"},
        )

        request._rand = lambda: 1.0
        request._sleep = mock.MagicMock()

        with self.assertRaises(HttpError):
            request.execute()
        request._sleep.assert_not_called()

    def test_null_postproc(self):
        resp, content = HttpRequest.null_postproc("foo", "bar")
        self.assertEqual(resp, "foo")
        self.assertEqual(content, "bar")


class TestBatch(unittest.TestCase):
    def setUp(self):
        model = JsonModel()
        self.request1 = HttpRequest(
            None,
            model.response,
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
            method="POST",
            body="{}",
            headers={"content-type": "application/json"},
        )

        self.request2 = HttpRequest(
            None,
            model.response,
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
            method="GET",
            body="",
            headers={"content-type": "application/json"},
        )

    def test_id_to_from_content_id_header(self):
        batch = BatchHttpRequest()
        self.assertEqual("12", batch._header_to_id(batch._id_to_header("12")))

    def test_invalid_content_id_header(self):
        batch = BatchHttpRequest()
        self.assertRaises(BatchError, batch._header_to_id, "[foo+x]")
        self.assertRaises(BatchError, batch._header_to_id, "foo+1")
        self.assertRaises(BatchError, batch._header_to_id, "<foo>")

    def test_serialize_request(self):
        batch = BatchHttpRequest()
        request = HttpRequest(
            None,
            None,
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
            method="POST",
            body="{}",
            headers={"content-type": "application/json"},
            methodId=None,
            resumable=None,
        )
        s = batch._serialize_request(request).splitlines()
        self.assertEqual(EXPECTED.splitlines(), s)

    def test_serialize_request_media_body(self):
        batch = BatchHttpRequest()
        f = open(datafile("small.png"), "rb")
        body = f.read()
        f.close()

        request = HttpRequest(
            None,
            None,
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
            method="POST",
            body=body,
            headers={"content-type": "application/json"},
            methodId=None,
            resumable=None,
        )
        # Just testing it shouldn't raise an exception.
        s = batch._serialize_request(request).splitlines()

    def test_serialize_request_no_body(self):
        batch = BatchHttpRequest()
        request = HttpRequest(
            None,
            None,
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
            method="POST",
            body=b"",
            headers={"content-type": "application/json"},
            methodId=None,
            resumable=None,
        )
        s = batch._serialize_request(request).splitlines()
        self.assertEqual(NO_BODY_EXPECTED.splitlines(), s)

    def test_serialize_get_request_no_body(self):
        batch = BatchHttpRequest()
        request = HttpRequest(
            None,
            None,
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
            method="GET",
            body=None,
            headers={"content-type": "application/json"},
            methodId=None,
            resumable=None,
        )
        s = batch._serialize_request(request).splitlines()
        self.assertEqual(NO_BODY_EXPECTED_GET.splitlines(), s)

    def test_deserialize_response(self):
        batch = BatchHttpRequest()
        resp, content = batch._deserialize_response(RESPONSE)

        self.assertEqual(200, resp.status)
        self.assertEqual("OK", resp.reason)
        self.assertEqual(11, resp.version)
        self.assertEqual('{"answer": 42}', content)

    def test_new_id(self):
        batch = BatchHttpRequest()

        id_ = batch._new_id()
        self.assertEqual("1", id_)

        id_ = batch._new_id()
        self.assertEqual("2", id_)

        batch.add(self.request1, request_id="3")

        id_ = batch._new_id()
        self.assertEqual("4", id_)

    def test_add(self):
        batch = BatchHttpRequest()
        batch.add(self.request1, request_id="1")
        self.assertRaises(KeyError, batch.add, self.request1, request_id="1")

    def test_add_fail_for_over_limit(self):
        from googleapiclient.http import MAX_BATCH_LIMIT

        batch = BatchHttpRequest()
        for i in range(0, MAX_BATCH_LIMIT):
            batch.add(
                HttpRequest(
                    None,
                    None,
                    "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
                    method="POST",
                    body="{}",
                    headers={"content-type": "application/json"},
                )
            )
        self.assertRaises(BatchError, batch.add, self.request1)

    def test_add_fail_for_resumable(self):
        batch = BatchHttpRequest()

        upload = MediaFileUpload(datafile("small.png"), chunksize=500, resumable=True)
        self.request1.resumable = upload
        with self.assertRaises(BatchError) as batch_error:
            batch.add(self.request1, request_id="1")
        str(batch_error.exception)

    def test_execute_empty_batch_no_http(self):
        batch = BatchHttpRequest()
        ret = batch.execute()
        self.assertEqual(None, ret)

    def test_execute(self):
        batch = BatchHttpRequest()
        callbacks = Callbacks()

        batch.add(self.request1, callback=callbacks.f)
        batch.add(self.request2, callback=callbacks.f)
        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    BATCH_RESPONSE,
                )
            ]
        )
        batch.execute(http=http)
        self.assertEqual({"foo": 42}, callbacks.responses["1"])
        self.assertEqual(None, callbacks.exceptions["1"])
        self.assertEqual({"baz": "qux"}, callbacks.responses["2"])
        self.assertEqual(None, callbacks.exceptions["2"])

    def test_execute_request_body(self):
        batch = BatchHttpRequest()

        batch.add(self.request1)
        batch.add(self.request2)
        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    "echo_request_body",
                )
            ]
        )
        try:
            batch.execute(http=http)
            self.fail("Should raise exception")
        except BatchError as e:
            boundary, _ = e.content.split(None, 1)
            self.assertEqual("--", boundary[:2])
            parts = e.content.split(boundary)
            self.assertEqual(4, len(parts))
            self.assertEqual("", parts[0])
            self.assertEqual("--", parts[3].rstrip())
            header = parts[1].splitlines()[1]
            self.assertEqual("Content-Type: application/http", header)

    def test_execute_request_body_with_custom_long_request_ids(self):
        batch = BatchHttpRequest()

        batch.add(self.request1, request_id="abc" * 20)
        batch.add(self.request2, request_id="def" * 20)
        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    "echo_request_body",
                )
            ]
        )
        try:
            batch.execute(http=http)
            self.fail("Should raise exception")
        except BatchError as e:
            boundary, _ = e.content.split(None, 1)
            self.assertEqual("--", boundary[:2])
            parts = e.content.split(boundary)
            self.assertEqual(4, len(parts))
            self.assertEqual("", parts[0])
            self.assertEqual("--", parts[3].rstrip())
            for partindex, request_id in ((1, "abc" * 20), (2, "def" * 20)):
                lines = parts[partindex].splitlines()
                for n, line in enumerate(lines):
                    if line.startswith("Content-ID:"):
                        # assert correct header folding
                        self.assertTrue(line.endswith("+"), line)
                        header_continuation = lines[n + 1]
                        self.assertEqual(
                            header_continuation,
                            " %s>" % request_id,
                            header_continuation,
                        )

    def test_execute_initial_refresh_oauth2(self):
        batch = BatchHttpRequest()
        callbacks = Callbacks()
        cred = MockCredentials("Foo", expired=True)

        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    BATCH_SINGLE_RESPONSE,
                )
            ]
        )

        cred.authorize(http)

        batch.add(self.request1, callback=callbacks.f)
        batch.execute(http=http)

        self.assertEqual({"foo": 42}, callbacks.responses["1"])
        self.assertIsNone(callbacks.exceptions["1"])

        self.assertEqual(1, cred._refreshed)

        self.assertEqual(1, cred._authorized)

        self.assertEqual(1, cred._applied)

    def test_execute_refresh_and_retry_on_401(self):
        batch = BatchHttpRequest()
        callbacks = Callbacks()
        cred_1 = MockCredentials("Foo")
        cred_2 = MockCredentials("Bar")

        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    BATCH_RESPONSE_WITH_401,
                ),
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    BATCH_SINGLE_RESPONSE,
                ),
            ]
        )

        creds_http_1 = HttpMockSequence([])
        cred_1.authorize(creds_http_1)

        creds_http_2 = HttpMockSequence([])
        cred_2.authorize(creds_http_2)

        self.request1.http = creds_http_1
        self.request2.http = creds_http_2

        batch.add(self.request1, callback=callbacks.f)
        batch.add(self.request2, callback=callbacks.f)
        batch.execute(http=http)

        self.assertEqual({"foo": 42}, callbacks.responses["1"])
        self.assertEqual(None, callbacks.exceptions["1"])
        self.assertEqual({"baz": "qux"}, callbacks.responses["2"])
        self.assertEqual(None, callbacks.exceptions["2"])

        self.assertEqual(1, cred_1._refreshed)
        self.assertEqual(0, cred_2._refreshed)

        self.assertEqual(1, cred_1._authorized)
        self.assertEqual(1, cred_2._authorized)

        self.assertEqual(1, cred_2._applied)
        self.assertEqual(2, cred_1._applied)

    def test_http_errors_passed_to_callback(self):
        batch = BatchHttpRequest()
        callbacks = Callbacks()
        cred_1 = MockCredentials("Foo")
        cred_2 = MockCredentials("Bar")

        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    BATCH_RESPONSE_WITH_401,
                ),
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    BATCH_RESPONSE_WITH_401,
                ),
            ]
        )

        creds_http_1 = HttpMockSequence([])
        cred_1.authorize(creds_http_1)

        creds_http_2 = HttpMockSequence([])
        cred_2.authorize(creds_http_2)

        self.request1.http = creds_http_1
        self.request2.http = creds_http_2

        batch.add(self.request1, callback=callbacks.f)
        batch.add(self.request2, callback=callbacks.f)
        batch.execute(http=http)

        self.assertEqual(None, callbacks.responses["1"])
        self.assertEqual(401, callbacks.exceptions["1"].resp.status)
        self.assertEqual(
            "Authorization Required", callbacks.exceptions["1"].resp.reason
        )
        self.assertEqual({"baz": "qux"}, callbacks.responses["2"])
        self.assertEqual(None, callbacks.exceptions["2"])

    def test_execute_global_callback(self):
        callbacks = Callbacks()
        batch = BatchHttpRequest(callback=callbacks.f)

        batch.add(self.request1)
        batch.add(self.request2)
        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    BATCH_RESPONSE,
                )
            ]
        )
        batch.execute(http=http)
        self.assertEqual({"foo": 42}, callbacks.responses["1"])
        self.assertEqual({"baz": "qux"}, callbacks.responses["2"])

    def test_execute_batch_http_error(self):
        callbacks = Callbacks()
        batch = BatchHttpRequest(callback=callbacks.f)

        batch.add(self.request1)
        batch.add(self.request2)
        http = HttpMockSequence(
            [
                (
                    {
                        "status": "200",
                        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
                    },
                    BATCH_ERROR_RESPONSE,
                )
            ]
        )
        batch.execute(http=http)
        self.assertEqual({"foo": 42}, callbacks.responses["1"])
        expected = (
            "<HttpError 403 when requesting "
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar returned "
            '"Access Not Configured". '
            "Details: \"[{'domain': 'usageLimits', 'reason': 'accessNotConfigured', 'message': 'Access Not Configured', 'debugInfo': 'QuotaState: BLOCKED'}]\">"
        )
        self.assertEqual(expected, str(callbacks.exceptions["2"]))


class TestRequestUriTooLong(unittest.TestCase):
    def test_turn_get_into_post(self):
        def _postproc(resp, content):
            return content

        http = HttpMockSequence(
            [
                ({"status": "200"}, "echo_request_body"),
                ({"status": "200"}, "echo_request_headers"),
            ]
        )

        # Send a long query parameter.
        query = {"q": "a" * MAX_URI_LENGTH + "?&"}
        req = HttpRequest(
            http,
            _postproc,
            "http://example.com?" + urllib.parse.urlencode(query),
            method="GET",
            body=None,
            headers={},
            methodId="foo",
            resumable=None,
        )

        # Query parameters should be sent in the body.
        response = req.execute()
        self.assertEqual(b"q=" + b"a" * MAX_URI_LENGTH + b"%3F%26", response)

        # Extra headers should be set.
        response = req.execute()
        self.assertEqual("GET", response["x-http-method-override"])
        self.assertEqual(str(MAX_URI_LENGTH + 8), response["content-length"])
        self.assertEqual("application/x-www-form-urlencoded", response["content-type"])


class TestStreamSlice(unittest.TestCase):
    """Test _StreamSlice."""

    def setUp(self):
        self.stream = io.BytesIO(b"0123456789")

    def test_read(self):
        s = _StreamSlice(self.stream, 0, 4)
        self.assertEqual(b"", s.read(0))
        self.assertEqual(b"0", s.read(1))
        self.assertEqual(b"123", s.read())

    def test_read_too_much(self):
        s = _StreamSlice(self.stream, 1, 4)
        self.assertEqual(b"1234", s.read(6))

    def test_read_all(self):
        s = _StreamSlice(self.stream, 2, 1)
        self.assertEqual(b"2", s.read(-1))


class TestResponseCallback(unittest.TestCase):
    """Test adding callbacks to responses."""

    def test_ensure_response_callback(self):
        m = JsonModel()
        request = HttpRequest(
            None,
            m.response,
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
            method="POST",
            body="{}",
            headers={"content-type": "application/json"},
        )
        h = HttpMockSequence([({"status": 200}, "{}")])
        responses = []

        def _on_response(resp, responses=responses):
            responses.append(resp)

        request.add_response_callback(_on_response)
        request.execute(http=h)
        self.assertEqual(1, len(responses))


class TestHttpMock(unittest.TestCase):
    def test_default_response_headers(self):
        http = HttpMock(datafile("zoo.json"))
        resp, content = http.request("http://example.com")
        self.assertEqual(resp.status, 200)

    def test_error_response(self):
        http = HttpMock(datafile("bad_request.json"), {"status": "400"})
        model = JsonModel()
        request = HttpRequest(
            http,
            model.response,
            "https://www.googleapis.com/someapi/v1/collection/?foo=bar",
            method="GET",
            headers={},
        )
        self.assertRaises(HttpError, request.execute)


class TestHttpBuild(unittest.TestCase):
    original_socket_default_timeout = None

    @classmethod
    def setUpClass(cls):
        cls.original_socket_default_timeout = socket.getdefaulttimeout()

    @classmethod
    def tearDownClass(cls):
        socket.setdefaulttimeout(cls.original_socket_default_timeout)

    def test_build_http_sets_default_timeout_if_none_specified(self):
        socket.setdefaulttimeout(None)
        http = build_http()
        self.assertIsInstance(http.timeout, int)
        self.assertGreater(http.timeout, 0)

    def test_build_http_default_timeout_can_be_overridden(self):
        socket.setdefaulttimeout(1.5)
        http = build_http()
        self.assertAlmostEqual(http.timeout, 1.5, delta=0.001)

    def test_build_http_default_timeout_can_be_set_to_zero(self):
        socket.setdefaulttimeout(0)
        http = build_http()
        self.assertEqual(http.timeout, 0)

    def test_build_http_default_308_is_excluded_as_redirect(self):
        http = build_http()
        self.assertTrue(308 not in http.redirect_codes)


class TestMediaUploadSerialization(unittest.TestCase):
    """Tests input validation and safe reconstruction behavior for MediaUpload.

    Covers mitigations for CWE-502 (Deserialization of Untrusted Data) and validates
    that arbitrary reflection and file manipulation vectors are strictly blocked.
    """

    def test_deserialize_untrusted_class_raises_value_error(self):
        """Verify that MediaUpload.new_from_json strictly rejects untrusted classes."""
        cases = [
            # Security test: Reject arbitrary standard library / built-in modules.
            # Prevents untrusted JSON from importing modules like 'os' or looking up
            # dangerous callables (e.g. 'os.system').
            ("os", "system"),
            # Security test: Reject non-upload classes in googleapiclient.http.
            # Even if the module name is valid, non-MediaUpload classes like
            # HttpRequest must be rejected to prevent unexpected dispatch.
            ("googleapiclient.http", "HttpRequest"),
            # Security test: Reject arbitrary external modules from sys.path.
            # Prevents untrusted JSON from triggering dynamic __import__() on modules
            # that might exist in /tmp, shared volumes, or writable site-packages (RCE).
            ("nonexistent_module", "CustomClass"),
        ]
        for module, class_name in cases:
            with self.subTest(module=module, class_name=class_name):
                payload = json.dumps({"_module": module, "_class": class_name})
                with self.assertRaisesRegex(
                    ValueError, "Refusing to deserialize untrusted class"
                ):
                    MediaUpload.new_from_json(payload)

    def test_deserialize_invalid_filename_raises_value_error(self):
        """Verify that MediaFileUpload.from_json rejects malformed filenames.

        Guards against type confusion and null-byte injection during filename parsing.
        """
        cases = [
            None,
            "",
            123,
            "/path/with/\x00/nullbyte",
        ]
        for invalid_filename in cases:
            with self.subTest(invalid_filename=invalid_filename):
                payload = json.dumps(
                    {
                        "_module": "googleapiclient.http",
                        "_class": "MediaFileUpload",
                        "_filename": invalid_filename,
                        "_mimetype": "text/plain",
                        "_chunksize": 1048576,
                        "_resumable": True,
                    }
                )
                with self.assertRaisesRegex(
                    ValueError, "Invalid or missing '_filename'"
                ):
                    MediaUpload.new_from_json(payload)

    def test_deserialize_valid_media_file_upload_roundtrip(self):
        """Verify legitimate MediaFileUpload roundtrip serialization.

        Ensures that valid MediaFileUpload instances continue to serialize and
        reconstruct correctly without breaking backwards compatibility.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = os.path.join(tmpdir, "test.txt")
            with open(test_file, "wb") as f:
                f.write(b"valid content")

            upload = MediaFileUpload(test_file, mimetype="text/plain", resumable=True)
            serialized = upload.to_json()

            deserialized = MediaUpload.new_from_json(serialized)
            self.assertIsInstance(deserialized, MediaFileUpload)
            self.assertEqual(deserialized.getbytes(0, 13), b"valid content")

    def test_deserialize_media_file_upload_default_fallbacks(self):
        """Verify fallback handling when _chunksize or _resumable are missing/null."""
        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = os.path.join(tmpdir, "test.txt")
            with open(test_file, "wb") as f:
                f.write(b"fallback test content")

            # Payload omitting _chunksize and _resumable (or with explicit null values)
            payload = json.dumps(
                {
                    "_module": "googleapiclient.http",
                    "_class": "MediaFileUpload",
                    "_filename": test_file,
                    "_chunksize": None,
                    "_resumable": None,
                }
            )

            deserialized = MediaUpload.new_from_json(payload)
            self.assertIsInstance(deserialized, MediaFileUpload)
            self.assertEqual(deserialized.chunksize(), DEFAULT_CHUNK_SIZE)
            self.assertFalse(deserialized.resumable())
            self.assertEqual(deserialized.getbytes(0, 21), b"fallback test content")

    def test_deserialize_invalid_field_types_raises_value_error(self):
        """Verify that MediaFileUpload.from_json rejects invalid field types."""
        cases = [
            # Invalid _chunksize
            ({"_chunksize": "not_an_int"}, "'_chunksize' must be an integer."),
            ({"_chunksize": True}, "'_chunksize' must be an integer."),
            ({"_chunksize": 1.5}, "'_chunksize' must be an integer."),
            # Invalid _resumable
            ({"_resumable": "true"}, "'_resumable' must be a boolean."),
            ({"_resumable": 1}, "'_resumable' must be a boolean."),
            # Invalid _mimetype
            ({"_mimetype": 123}, "'_mimetype' must be a string."),
            ({"_mimetype": False}, "'_mimetype' must be a string."),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = os.path.join(tmpdir, "test.txt")
            with open(test_file, "wb") as f:
                f.write(b"content")

            for override, error_msg in cases:
                with self.subTest(override=override):
                    data = {
                        "_module": "googleapiclient.http",
                        "_class": "MediaFileUpload",
                        "_filename": test_file,
                        "_chunksize": DEFAULT_CHUNK_SIZE,
                        "_resumable": True,
                        "_mimetype": "text/plain",
                    }
                    data.update(override)
                    payload = json.dumps(data)
                    with self.assertRaisesRegex(ValueError, error_msg):
                        MediaUpload.new_from_json(payload)

    def test_deserialize_non_dict_payload_raises_value_error(self):
        """Verify that non-dictionary JSON payloads raise ValueError."""
        cases = [
            "[]",
            '"string_payload"',
            "123",
            "true",
            "null",
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(
                    ValueError, "Serialized MediaUpload data must be a JSON object."
                ):
                    MediaUpload.new_from_json(payload)

                with self.assertRaisesRegex(
                    ValueError, "Serialized MediaFileUpload data must be a JSON object."
                ):
                    MediaFileUpload.from_json(payload)


class _FakeUniverseCredentials(google.auth.credentials.Credentials):
    """Lightweight in-memory Credentials fake with configurable universe_domain."""

    def __init__(self, universe_domain, valid=True):
        super().__init__()
        self.token = "fake-token" if valid else None
        self._universe_domain = universe_domain
        self._valid = valid
        self.before_request = mock.create_autospec(
            super().before_request, spec_set=True
        )
        self.refresh = mock.create_autospec(super().refresh, spec_set=True)

    def refresh(self, request):
        pass  # pragma: NO COVER

    @property
    def universe_domain(self):
        return self._universe_domain

    @property
    def valid(self):
        return self._valid

    @property
    def expired(self):
        return not self._valid


def _make_universe_credentials(universe_domain, valid=True):
    return _FakeUniverseCredentials(universe_domain, valid=valid)


def _read_datafile(filename):
    with open(datafile(filename), "r") as f:
        return f.read()


class _UniverseTestMixin:
    """Shared constants and transport helpers for universe validation tests."""

    FAKE_UNIVERSE = "foo.com"
    OTHER_UNIVERSE = "bar.com"
    BATCH_HEADERS = {
        "status": "200",
        "content-type": 'multipart/mixed; boundary="batch_foobarbaz"',
    }

    def _clear_universe_env(self):
        environ_patcher = mock.patch.dict(os.environ)
        environ_patcher.start()
        self.addCleanup(environ_patcher.stop)
        os.environ.pop("GOOGLE_CLOUD_UNIVERSE_DOMAIN", None)
        os.environ.pop("GOOGLE_API_USE_MTLS_ENDPOINT", None)

    def _make_authorized_http(self, universe_domain, responses=(), valid=True):
        creds = _make_universe_credentials(universe_domain, valid=valid)
        http_mock = HttpMockSequence(list(responses))
        http = google_auth_httplib2.AuthorizedHttp(creds, http=http_mock)
        return http, creds, http_mock


@unittest.skipUnless(HAS_UNIVERSE, "google-api-core >= 2.18.0 is required")
class TestExecuteUniverseValidation(_UniverseTestMixin, unittest.TestCase):
    """Per-request execute(http=...) and batch overrides validate universe_domain."""

    def setUp(self):
        self._clear_universe_env()

    def _build_zoo(self, universe_domain=None, credentials_universe=None):
        if credentials_universe is None:
            credentials_universe = universe_domain or universe.DEFAULT_UNIVERSE
        client_options = (
            {"universe_domain": universe_domain}
            if universe_domain is not None
            else None
        )
        http = google_auth_httplib2.AuthorizedHttp(
            _make_universe_credentials(credentials_universe),
            http=HttpMockSequence([]),
        )
        return build_from_document(
            _read_datafile("zoo.json"),
            http=http,
            client_options=client_options,
        )

    @parameterized.expand(
        [
            ("custom_creds_on_default_resource", None, "foo.com"),
            ("default_creds_on_custom_resource", "foo.com", "googleapis.com"),
            ("other_universe_creds_on_custom_resource", "foo.com", "bar.com"),
        ]
    )
    def test_http_request_execute_http_override_mismatch_raises(
        self, _, resource_universe, override_universe
    ):
        request = self._build_zoo(universe_domain=resource_universe).animals().list()
        override_http, override_creds, http_mock = self._make_authorized_http(
            override_universe
        )
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            request.execute(http=override_http)
        self.assertEqual(http_mock.request_sequence, [])
        override_creds.before_request.assert_not_called()

    def test_http_request_execute_request_attr_credentials_mismatch_raises(self):
        request = self._build_zoo().animals().list()
        creds = _make_universe_credentials(self.FAKE_UNIVERSE)
        http_mock = HttpMockSequence([])

        def fake_request(*args, **kwargs):
            return http_mock.request(*args, **kwargs)  # pragma: NO COVER

        fake_request.credentials = creds

        class RequestAttrTransport:
            request = staticmethod(fake_request)

        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            request.execute(http=RequestAttrTransport())
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_http_request_execute_http_override_matching_universe_succeeds(self):
        request = self._build_zoo(universe_domain=self.FAKE_UNIVERSE).animals().list()
        override_http, _, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE, responses=[({"status": "200"}, '{"items": []}')]
        )

        self.assertEqual(request.execute(http=override_http), {"items": []})
        self.assertEqual(len(http_mock.request_sequence), 1)
        self.assertIn(self.FAKE_UNIVERSE, http_mock.request_sequence[0][0])

    @parameterized.expand(
        [
            ("anonymous_credentials", True),
            ("unauthenticated_http", False),
        ]
    )
    def test_http_request_execute_http_override_exempt_transport_succeeds(
        self, _, wrap_anonymous
    ):
        request = self._build_zoo(universe_domain=self.FAKE_UNIVERSE).animals().list()
        http_mock = HttpMockSequence([({"status": "200"}, "{}")])
        override_http = (
            google_auth_httplib2.AuthorizedHttp(
                google.auth.credentials.AnonymousCredentials(), http=http_mock
            )
            if wrap_anonymous
            else http_mock
        )

        result = request.execute(http=override_http)

        self.assertEqual(result, {})
        self.assertEqual(len(http_mock.request_sequence), 1)

    @unittest.skipUnless(
        hasattr(google.auth.compute_engine.Credentials, "universe_domain"),
        "google-auth >= 2.28.0 is required",
    )
    def test_http_request_execute_http_override_uncached_compute_engine_mismatch(self):
        request = self._build_zoo().animals().list()

        gce_creds = google.auth.compute_engine.Credentials()
        gce_creds._universe_domain_cached = False
        http_mock = HttpMockSequence([])
        override_http = google_auth_httplib2.AuthorizedHttp(gce_creds, http=http_mock)

        with mock.patch.object(
            google.auth.compute_engine.Credentials,
            "universe_domain",
            new_callable=mock.PropertyMock,
            return_value=self.FAKE_UNIVERSE,
        ) as mock_universe_domain, mock.patch.object(
            gce_creds, "before_request", autospec=True, spec_set=True
        ):
            with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
                request.execute(http=override_http)
            self.assertEqual(http_mock.request_sequence, [])
            gce_creds.before_request.assert_not_called()

        mock_universe_domain.assert_called_once_with()

    def test_http_request_mutated_http_attribute_mismatch_raises(self):
        request = self._build_zoo().animals().list()
        request.http, creds, http_mock = self._make_authorized_http(self.FAKE_UNIVERSE)
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            request.execute()
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_http_request_next_page_preserves_universe_validation(self):
        gdu_http, _, _ = self._make_authorized_http(universe.DEFAULT_UNIVERSE)
        drive = build_from_document(_read_datafile("drive.json"), http=gdu_http)
        request = drive.changes().list(pageToken="1")
        next_request = drive.changes().list_next(
            request, {"nextPageToken": "next-token"}
        )

        override_http, creds, http_mock = self._make_authorized_http(self.FAKE_UNIVERSE)
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            next_request.execute(http=override_http)
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_http_request_to_from_json_preserves_universe_validation(self):
        request = self._build_zoo().animals().list()
        mismatched_http, creds, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE
        )
        restored = HttpRequest.from_json(
            request.to_json(), mismatched_http, request.postproc
        )
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            restored.execute()
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_http_request_next_chunk_http_override_mismatch_raises(self):
        upload = MediaInMemoryUpload(
            b"hello world", mimetype="text/plain", resumable=True
        )
        request = self._build_zoo().animals().insert(body={}, media_body=upload)
        override_http, creds, http_mock = self._make_authorized_http(self.FAKE_UNIVERSE)
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            request.next_chunk(http=override_http)
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_media_download_next_chunk_mutated_http_mismatch_raises(self):
        request = self._build_zoo().animals().get_media(name="Lion")
        request.http, creds, http_mock = self._make_authorized_http(self.FAKE_UNIVERSE)
        download = MediaIoBaseDownload(io.BytesIO(), request)
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            download.next_chunk()
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_standalone_http_request_without_universe_allows_custom_credentials(self):
        http, _, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE, responses=[({"status": "200"}, "{}")]
        )
        request = HttpRequest(
            http, JsonModel().response, "https://custom.example.com/resource"
        )
        self.assertEqual(request.execute(), {})
        self.assertEqual(len(http_mock.request_sequence), 1)

    @parameterized.expand(
        [
            ("custom_creds_on_default_batch", None, "foo.com"),
            ("default_creds_on_custom_batch", "foo.com", "googleapis.com"),
            ("other_universe_creds_on_custom_batch", "foo.com", "bar.com"),
        ]
    )
    def test_batch_execute_http_override_mismatch_raises(
        self, _, resource_universe, override_universe
    ):
        zoo = self._build_zoo(universe_domain=resource_universe)
        batch = zoo.new_batch_http_request()
        batch.add(zoo.animals().list())

        override_http, creds, http_mock = self._make_authorized_http(
            override_universe, valid=False
        )
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            batch.execute(http=override_http)
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()
        creds.refresh.assert_not_called()

    def test_batch_execute_http_override_matching_universe_succeeds(self):
        zoo = self._build_zoo(universe_domain=self.FAKE_UNIVERSE)
        batch = zoo.new_batch_http_request()
        callbacks = Callbacks()
        batch.add(zoo.animals().list(), callback=callbacks.f)

        batch_response = (
            self.BATCH_HEADERS,
            BATCH_SINGLE_RESPONSE,
        )
        override_http, _, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE, responses=[batch_response]
        )

        batch.execute(http=override_http)

        self.assertEqual(callbacks.responses["1"], {"foo": 42})
        self.assertEqual(len(http_mock.request_sequence), 1)
        self.assertIn(self.FAKE_UNIVERSE, http_mock.request_sequence[0][0])

    def test_batch_execute_http_override_anonymous_succeeds(self):
        zoo = self._build_zoo(universe_domain=self.FAKE_UNIVERSE)
        batch = zoo.new_batch_http_request()
        callbacks = Callbacks()
        batch.add(zoo.animals().list(), callback=callbacks.f)

        anon_mock = HttpMockSequence(
            [
                (
                    self.BATCH_HEADERS,
                    BATCH_SINGLE_RESPONSE,
                )
            ]
        )
        anon_http = google_auth_httplib2.AuthorizedHttp(
            google.auth.credentials.AnonymousCredentials(), http=anon_mock
        )

        batch.execute(http=anon_http)

        self.assertEqual(callbacks.responses["1"], {"foo": 42})
        self.assertEqual(len(anon_mock.request_sequence), 1)

    @unittest.skipUnless(
        hasattr(google.auth.compute_engine.Credentials, "universe_domain"),
        "google-auth >= 2.28.0 is required",
    )
    def test_batch_execute_http_override_uncached_compute_engine_mismatch(self):
        zoo = self._build_zoo()
        batch = zoo.new_batch_http_request()
        batch.add(zoo.animals().list())

        gce_creds = google.auth.compute_engine.Credentials()
        gce_creds._universe_domain_cached = False
        http_mock = HttpMockSequence([])
        override_http = google_auth_httplib2.AuthorizedHttp(gce_creds, http=http_mock)

        with mock.patch.object(
            google.auth.compute_engine.Credentials,
            "universe_domain",
            new_callable=mock.PropertyMock,
            return_value=self.FAKE_UNIVERSE,
        ) as mock_universe_domain, mock.patch.object(
            gce_creds, "before_request", autospec=True, spec_set=True
        ), mock.patch.object(
            gce_creds, "refresh", autospec=True, spec_set=True
        ):
            with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
                batch.execute(http=override_http)
            self.assertEqual(http_mock.request_sequence, [])
            gce_creds.before_request.assert_not_called()
            gce_creds.refresh.assert_not_called()

        mock_universe_domain.assert_called_once_with()

    def test_batch_execute_cross_universe_subrequest_raises(self):
        batch = self._build_zoo().new_batch_http_request()
        batch.add(self._build_zoo(universe_domain=self.FAKE_UNIVERSE).animals().list())

        gdu_http, creds, http_mock = self._make_authorized_http(
            universe.DEFAULT_UNIVERSE
        )
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            batch.execute(http=gdu_http)
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    @parameterized.expand(
        [
            ("legacy_default_uri", None, "https://www.googleapis.com/zoo/v1/animals"),
            (
                "api_specific_googleapis_uri",
                "https://storage.googleapis.com/batch/storage/v1",
                "https://storage.googleapis.com/x",
            ),
        ]
    )
    def test_batch_execute_googleapis_uri_with_custom_universe_override_raises(
        self, _, batch_uri, request_uri
    ):
        batch = BatchHttpRequest(batch_uri=batch_uri)
        batch.add(HttpRequest(None, JsonModel().response, request_uri))
        tpc_http, creds, http_mock = self._make_authorized_http(self.FAKE_UNIVERSE)
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            batch.execute(http=tpc_http)
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_batch_execute_api_specific_googleapis_uri_with_tpc_subrequest_raises(self):
        tpc_http, creds, http_mock = self._make_authorized_http(self.FAKE_UNIVERSE)
        tpc_zoo = build_from_document(
            _read_datafile("zoo.json"),
            http=tpc_http,
            client_options={"universe_domain": self.FAKE_UNIVERSE},
        )
        batch = BatchHttpRequest(batch_uri="https://www.googleapis.com/batch/zoo/v1")
        batch.add(tpc_zoo.animals().list())

        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            batch.execute()
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_batch_execute_custom_uri_uses_subrequest_universe(self):
        batch = BatchHttpRequest(batch_uri="https://custom.example.com/batch")
        batch.add(self._build_zoo().animals().list())

        tpc_http, creds, http_mock = self._make_authorized_http(self.FAKE_UNIVERSE)
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            batch.execute(http=tpc_http)
        self.assertEqual(http_mock.request_sequence, [])
        creds.before_request.assert_not_called()

    def test_standalone_batch_allows_custom_credentials(self):
        batch = BatchHttpRequest(batch_uri="https://custom.example.com/batch")
        callbacks = Callbacks()
        batch.add(
            HttpRequest(
                None, JsonModel().response, "https://custom.example.com/resource"
            ),
            callback=callbacks.f,
        )
        batch_response = (
            self.BATCH_HEADERS,
            BATCH_SINGLE_RESPONSE,
        )
        tpc_http, _, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE, responses=[batch_response]
        )

        batch.execute(http=tpc_http)

        self.assertEqual(callbacks.responses["1"], {"foo": 42})
        self.assertEqual(len(http_mock.request_sequence), 1)

    def test_batch_execute_mutated_subrequest_http_mismatch_raises(self):
        zoo = self._build_zoo()
        batch = zoo.new_batch_http_request()
        req = zoo.animals().list()
        req.http, tpc_creds, _ = self._make_authorized_http(self.FAKE_UNIVERSE)
        batch.add(req)

        gdu_http, _, gdu_http_mock = self._make_authorized_http(
            universe.DEFAULT_UNIVERSE
        )
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            batch.execute(http=gdu_http)
        self.assertEqual(gdu_http_mock.request_sequence, [])
        tpc_creds.before_request.assert_not_called()

    def test_batch_execute_second_subrequest_mutated_http_mismatch_raises(self):
        zoo = self._build_zoo()
        batch = zoo.new_batch_http_request()
        batch.add(zoo.animals().list())

        second_req = zoo.animals().list()
        second_req.http, tpc_creds, _ = self._make_authorized_http(self.FAKE_UNIVERSE)
        batch.add(second_req)

        gdu_http, _, gdu_http_mock = self._make_authorized_http(
            universe.DEFAULT_UNIVERSE
        )
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            batch.execute(http=gdu_http)
        self.assertEqual(gdu_http_mock.request_sequence, [])
        tpc_creds.before_request.assert_not_called()

    def test_batch_execute_second_subrequest_cross_universe_raises(self):
        gdu_zoo = self._build_zoo()
        tpc_zoo = self._build_zoo(universe_domain=self.FAKE_UNIVERSE)
        batch = BatchHttpRequest(batch_uri="https://custom.example.com/batch")
        batch.add(gdu_zoo.animals().list())
        batch.add(tpc_zoo.animals().list())

        gdu_http, creds, gdu_http_mock = self._make_authorized_http(
            universe.DEFAULT_UNIVERSE
        )
        with self.assertRaisesRegex(universe.UniverseMismatchError, r"universe"):
            batch.execute(http=gdu_http)
        self.assertEqual(gdu_http_mock.request_sequence, [])
        creds.before_request.assert_not_called()


class TestExecuteWithoutUniverseSupport(_UniverseTestMixin, unittest.TestCase):
    """Per-request execute(http=...) on google-api-core < 2.18.0."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "_universe_no_universe_http_test", _universe.__file__
        )
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(
            sys.modules, {"google.api_core.universe": None}
        ), mock.patch.dict(google.api_core.__dict__):
            google.api_core.__dict__.pop("universe", None)
            spec.loader.exec_module(module)
        module.APICoreVersionError = APICoreVersionError
        cls.legacy_universe = module

    def setUp(self):
        self._clear_universe_env()

        discovery_patcher = mock.patch.object(
            discovery_module, "_universe", self.legacy_universe
        )
        http_patcher = mock.patch.object(http_module, "_universe", self.legacy_universe)
        discovery_patcher.start()
        http_patcher.start()
        self.addCleanup(discovery_patcher.stop)
        self.addCleanup(http_patcher.stop)

    def test_http_request_execute_http_override_custom_universe_raises(self):
        zoo = build_from_document(_read_datafile("zoo.json"), http=HttpMockSequence([]))
        request = zoo.animals().list()

        override_http, tpc_creds, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE
        )

        with self.assertRaises(APICoreVersionError):
            request.execute(http=override_http)

        self.assertEqual(http_mock.request_sequence, [])
        tpc_creds.before_request.assert_not_called()

    def test_http_request_next_chunk_http_override_custom_universe_raises(self):
        zoo = build_from_document(_read_datafile("zoo.json"), http=HttpMockSequence([]))
        upload = MediaInMemoryUpload(b"hello", mimetype="text/plain", resumable=True)
        request = zoo.animals().insert(body={}, media_body=upload)

        override_http, tpc_creds, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE
        )

        with self.assertRaises(APICoreVersionError):
            request.next_chunk(http=override_http)

        self.assertEqual(http_mock.request_sequence, [])
        tpc_creds.before_request.assert_not_called()

    def test_batch_execute_http_override_custom_universe_raises(self):
        zoo = build_from_document(_read_datafile("zoo.json"), http=HttpMockSequence([]))
        batch = zoo.new_batch_http_request()
        batch.add(zoo.animals().list())

        override_http, tpc_creds, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE
        )

        with self.assertRaises(APICoreVersionError):
            batch.execute(http=override_http)

        self.assertEqual(http_mock.request_sequence, [])
        tpc_creds.before_request.assert_not_called()

    def test_batch_execute_api_specific_googleapis_uri_custom_universe_raises(self):
        batch = BatchHttpRequest(batch_uri="https://www.googleapis.com/batch/zoo/v1")
        batch.add(
            HttpRequest(
                None, JsonModel().response, "https://www.googleapis.com/zoo/v1/animals"
            )
        )

        override_http, tpc_creds, http_mock = self._make_authorized_http(
            self.FAKE_UNIVERSE
        )

        with self.assertRaises(APICoreVersionError):
            batch.execute(http=override_http)

        self.assertEqual(http_mock.request_sequence, [])
        tpc_creds.before_request.assert_not_called()

    def test_batch_execute_subrequest_custom_universe_raises(self):
        zoo = build_from_document(_read_datafile("zoo.json"), http=HttpMockSequence([]))
        batch = zoo.new_batch_http_request()
        req = zoo.animals().list()

        tpc_creds = _make_universe_credentials(self.FAKE_UNIVERSE)
        req.http = google_auth_httplib2.AuthorizedHttp(
            tpc_creds, http=HttpMockSequence([])
        )
        batch.add(req)

        gdu_http_mock = HttpMockSequence([])
        gdu_http = google_auth_httplib2.AuthorizedHttp(
            _make_universe_credentials("googleapis.com"), http=gdu_http_mock
        )

        with self.assertRaises(APICoreVersionError):
            batch.execute(http=gdu_http)

        self.assertEqual(gdu_http_mock.request_sequence, [])
        tpc_creds.before_request.assert_not_called()

    def test_http_request_execute_default_universe_succeeds(self):
        zoo = build_from_document(_read_datafile("zoo.json"), http=HttpMockSequence([]))
        request = zoo.animals().list()

        gdu_creds = _make_universe_credentials("googleapis.com")
        http_mock = HttpMockSequence([({"status": "200"}, "{}")])
        override_http = google_auth_httplib2.AuthorizedHttp(gdu_creds, http=http_mock)

        self.assertEqual(request.execute(http=override_http), {})
        self.assertEqual(len(http_mock.request_sequence), 1)

    def test_batch_execute_default_universe_succeeds(self):
        zoo = build_from_document(_read_datafile("zoo.json"), http=HttpMockSequence([]))
        batch = zoo.new_batch_http_request()
        callbacks = Callbacks()
        batch.add(zoo.animals().list(), callback=callbacks.f)

        gdu_creds = _make_universe_credentials("googleapis.com")
        http_mock = HttpMockSequence(
            [
                (
                    self.BATCH_HEADERS,
                    BATCH_SINGLE_RESPONSE,
                )
            ]
        )
        override_http = google_auth_httplib2.AuthorizedHttp(gdu_creds, http=http_mock)

        batch.execute(http=override_http)

        self.assertEqual(callbacks.responses["1"], {"foo": 42})
        self.assertEqual(len(http_mock.request_sequence), 1)

    def test_media_download_next_chunk_custom_universe_raises(self):
        zoo = build_from_document(_read_datafile("zoo.json"), http=HttpMockSequence([]))
        request = zoo.animals().get_media(name="Lion")

        tpc_creds = _make_universe_credentials(self.FAKE_UNIVERSE)
        http_mock = HttpMockSequence([])
        request.http = google_auth_httplib2.AuthorizedHttp(tpc_creds, http=http_mock)
        download = MediaIoBaseDownload(io.BytesIO(), request)

        with self.assertRaises(APICoreVersionError):
            download.next_chunk()

        self.assertEqual(http_mock.request_sequence, [])
        tpc_creds.before_request.assert_not_called()

    def test_standalone_http_request_allows_custom_credentials(self):
        tpc_creds = _make_universe_credentials(self.FAKE_UNIVERSE)
        http_mock = HttpMockSequence([({"status": "200"}, "{}")])
        http = google_auth_httplib2.AuthorizedHttp(tpc_creds, http=http_mock)
        request = HttpRequest(
            http, JsonModel().response, "https://custom.example.com/resource"
        )

        self.assertEqual(request.execute(), {})
        self.assertEqual(len(http_mock.request_sequence), 1)

    def test_standalone_batch_allows_custom_credentials(self):
        batch = BatchHttpRequest(batch_uri="https://custom.example.com/batch")
        callbacks = Callbacks()
        batch.add(
            HttpRequest(
                None, JsonModel().response, "https://custom.example.com/resource"
            ),
            callback=callbacks.f,
        )
        tpc_creds = _make_universe_credentials(self.FAKE_UNIVERSE)
        http_mock = HttpMockSequence(
            [
                (
                    self.BATCH_HEADERS,
                    BATCH_SINGLE_RESPONSE,
                )
            ]
        )
        http = google_auth_httplib2.AuthorizedHttp(tpc_creds, http=http_mock)

        batch.execute(http=http)

        self.assertEqual(callbacks.responses["1"], {"foo": 42})
        self.assertEqual(len(http_mock.request_sequence), 1)


class TestExecuteWithoutUniverseAttribute(_UniverseTestMixin, unittest.TestCase):
    """Requests and batches created by an earlier release keep working."""

    def test_request_created_before_universe_tracking(self):
        request = HttpRequest(
            HttpMockSequence([({"status": "200"}, "{}")]),
            JsonModel().response,
            "https://custom.example.com/resource",
        )
        # A request pickled by an earlier release has no _universe_domain.
        del request.__dict__["_universe_domain"]
        request = pickle.loads(pickle.dumps(request))

        self.assertIsNone(request._universe_domain)
        self.assertEqual(request.execute(), {})

    def test_batch_created_before_universe_tracking(self):
        batch = BatchHttpRequest(batch_uri="https://custom.example.com/batch")
        # A batch pickled by an earlier release has no _universe_domain.
        del batch.__dict__["_universe_domain"]
        batch = pickle.loads(pickle.dumps(batch))
        self.assertIsNone(batch._universe_domain)
        callbacks = Callbacks()
        batch.add(
            HttpRequest(
                None, JsonModel().response, "https://custom.example.com/resource"
            ),
            callback=callbacks.f,
        )

        batch.execute(
            http=HttpMockSequence([(self.BATCH_HEADERS, BATCH_SINGLE_RESPONSE)])
        )

        self.assertEqual(callbacks.responses["1"], {"foo": 42})

    def test_from_json_without_universe_domain_key(self):
        request = HttpRequest(
            None, JsonModel().response, "https://custom.example.com/resource"
        )
        payload = json.loads(request.to_json())
        payload.pop("_universe_domain", None)

        http_mock = HttpMockSequence([({"status": "200"}, "{}")])
        restored = HttpRequest.from_json(
            json.dumps(payload), http_mock, request.postproc
        )

        self.assertIsNone(restored._universe_domain)
        self.assertEqual(restored.execute(), {})
        self.assertEqual(len(http_mock.request_sequence), 1)

    @parameterized.expand(
        [
            (
                "http_request",
                lambda: HttpRequest(
                    None, JsonModel().response, "https://www.foo.com/zoo/v1/animals"
                ),
            ),
            (
                "batch_http_request",
                lambda: BatchHttpRequest(batch_uri="https://www.foo.com/batch/zoo/v1"),
            ),
        ]
    )
    def test_pickle_preserves_existing_universe_domain(self, _, factory):
        obj = factory()
        obj._universe_domain = self.FAKE_UNIVERSE
        restored = pickle.loads(pickle.dumps(obj))
        self.assertEqual(restored._universe_domain, self.FAKE_UNIVERSE)

    def test_legacy_googleapis_batch_pickle_infers_default_universe(self):
        batch = BatchHttpRequest(batch_uri="https://www.googleapis.com/batch/zoo/v1")
        del batch.__dict__["_universe_domain"]
        restored = pickle.loads(pickle.dumps(batch))
        self.assertEqual(restored._universe_domain, _universe.DEFAULT_UNIVERSE)

    def test_batch_allows_subrequest_missing_universe_attr(self):
        """BatchHttpRequest handles a subrequest lacking _universe_domain."""
        subrequest = HttpRequest(
            None, JsonModel().response, "https://custom.example.com/resource"
        )
        del subrequest.__dict__["_universe_domain"]
        batch = BatchHttpRequest(batch_uri="https://custom.example.com/batch")
        callbacks = Callbacks()
        batch.add(subrequest, callback=callbacks.f)

        batch.execute(
            http=HttpMockSequence([(self.BATCH_HEADERS, BATCH_SINGLE_RESPONSE)])
        )

        self.assertEqual(callbacks.responses["1"], {"foo": 42})

    def test_media_download_allows_request_missing_universe_attr(self):
        """MediaIoBaseDownload handles a request lacking _universe_domain."""
        http_mock = HttpMockSequence(
            [({"status": "200", "content-length": "5"}, b"hello")]
        )
        request = HttpRequest(
            http_mock, JsonModel().response, "https://custom.example.com/media"
        )
        del request.__dict__["_universe_domain"]
        buf = io.BytesIO()

        _, done = MediaIoBaseDownload(buf, request).next_chunk()

        self.assertTrue(done)
        self.assertEqual(buf.getvalue(), b"hello")


if __name__ == "__main__":
    logging.getLogger().setLevel(logging.ERROR)
    unittest.main()
