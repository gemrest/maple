"""Set MAPLE_BINARY to test an executable other than build/maple."""

import os
import pathlib
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import time
import unittest

CONFIGURATION_TIMEOUT_SECONDS = 0.5
CONNECTION_TIMEOUT_SECONDS = 2
IDLE_CONNECTION_TIMEOUT_SECONDS = 1
MINIMUM_REQUEST_LIFETIME_SECONDS = 4
MINIMUM_TRANSFER_LIFETIME_SECONDS = 14
PROCESS_EXIT_TIMEOUT_SECONDS = 2
QUEUED_REQUEST_TIMEOUT_SECONDS = 35
RECEIVE_BUFFER_BYTES = 65536
REQUEST_EXPIRY_TIMEOUT_SECONDS = 7
REQUEST_FRAGMENT_DELAY_SECONDS = 0.02
RESPONSE_PREFIX_BYTES = 4096
SERVER_SETTLE_SECONDS = 0.1
SHUTDOWN_SETTLE_SECONDS = 0.05
STARTUP_POLL_INTERVAL_SECONDS = 0.01
STARTUP_PROBE_TIMEOUT_SECONDS = 0.1
STARTUP_TIMEOUT_SECONDS = 3
TRANSFER_EXPIRY_TIMEOUT_SECONDS = 17

class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(test_class):
        test_class.binary = pathlib.Path(os.environ.get('MAPLE_BINARY', 'build/maple')).resolve()
        test_class.certificates = tempfile.TemporaryDirectory(prefix='maple-certificates-')
        test_class.certificate_directory = pathlib.Path(test_class.certificates.name)

        subprocess.run(
            ['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt',
             'ec_paramgen_curve:prime256v1', '-nodes', '-days', '1',
             '-subj', '/CN=localhost', '-keyout', str(test_class.certificate_directory / 'private.pem'),
             '-out', str(test_class.certificate_directory / 'public.pem')],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        test_class.context = ssl._create_unverified_context()

    @classmethod
    def tearDownClass(test_class):
        test_class.certificates.cleanup()

    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory(prefix='maple-server-')

        self.addCleanup(self.workspace.cleanup)

        self.directory = pathlib.Path(self.workspace.name)
        self.content = self.directory / '.maple/gmi'

        self.content.mkdir(parents=True)
        (self.content / 'index.gmi').write_bytes(b'INDEX')
        (self.content / 'existing.gmi').write_bytes(b'ORIGINAL')
        (self.directory / 'outside').mkdir()
        (self.directory / 'outside/index.gmi').write_bytes(b'OUTSIDE')

        for name in ('public.pem', 'private.pem'):
            shutil.copyfile(self.certificate_directory / name, self.directory / '.maple' / name)

        self.environment = {
            key: value for key, value in os.environ.items()
            if not key.startswith('TITAN') and key != 'MAPLE_PORT'
        }

    def start(self, **settings):
        with socket.socket() as reservation:
            reservation.bind(('', 0))

            self.port = reservation.getsockname()[1]

        environment = self.environment.copy()

        environment.update(TITAN='1', TITAN_MAX_SIZE='8192', MAPLE_PORT=str(self.port))
        environment.update(settings)

        self.process = subprocess.Popen(
            [str(self.binary)], cwd=self.directory, env=environment,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )

        self.addCleanup(self.stop)

        startup_deadline_seconds = time.monotonic() + STARTUP_TIMEOUT_SECONDS

        while time.monotonic() < startup_deadline_seconds:
            if self.process.poll() is not None:
                error = self.process.stderr.read().decode(errors='replace')

                self.fail(f'Server exited at startup ({self.process.returncode}): {error}')

            try:
                with socket.create_connection(('127.0.0.1', self.port), timeout=STARTUP_PROBE_TIMEOUT_SECONDS):
                    return
            except ConnectionRefusedError:
                time.sleep(STARTUP_POLL_INTERVAL_SECONDS)

        self.fail('Server did not start')

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()

        try:
            self.process.wait(timeout=PROCESS_EXIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=PROCESS_EXIT_TIMEOUT_SECONDS)

        self.process.stderr.close()

    def connect(self, timeout_seconds=CONNECTION_TIMEOUT_SECONDS):
        connection = socket.create_connection(('127.0.0.1', self.port), timeout=timeout_seconds)

        try:
            return self.context.wrap_socket(connection, server_hostname='localhost')
        except BaseException:
            connection.close()

            raise

    def request(self, *parts):
        with self.connect() as connection:
            for index, part in enumerate(parts):
                if index:
                    time.sleep(REQUEST_FRAGMENT_DELAY_SECONDS)

                connection.sendall(part)

            return self.read_response(connection)

    @staticmethod
    def read_response(connection):
        with connection.makefile('rb') as stream:
            return stream.read()

    def upload(self, path, body, declared_size_bytes=None, token=''):
        declared_size_bytes = len(body) if declared_size_bytes is None else declared_size_bytes
        header = f'titan://localhost{path};mime=text/gemini;size={declared_size_bytes}'

        if token:
            header += ';token=' + token

        return self.request(header.encode() + b'\r\n' + body)

    def test_query_does_not_change_path(self):
        self.start()

        for url, body in (
            ('gemini://localhost?next=/existing.gmi', b'INDEX'),
            ('gemini://localhost/?next=/existing.gmi', b'INDEX'),
            ('gemini://localhost/existing.gmi?next=/missing.gmi;size=1', b'ORIGINAL'),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.request(url.encode() + b'\r\n'),
                                 b'20 text/gemini\r\n' + body)

    def test_case_insensitive_schemes(self):
        self.start(TITAN='TrUe')

        for scheme in ('GEMINI', 'GeMiNi'):
            with self.subTest(scheme=scheme):
                self.assertEqual(self.request(f'{scheme}://localhost/existing.gmi\r\n'.encode()),
                                 b'20 text/gemini\r\nORIGINAL')

        for scheme, body in (('TITAN', b'ONE'), ('TiTaN', b'TWO')):
            with self.subTest(scheme=scheme):
                response = self.request(
                    f'{scheme}://localhost/new.GmI;size=3;mime=text/gemini\r\n'.encode() + body,
                )

                self.assertTrue(response.startswith(b'20'), response)
                self.assertEqual((self.content / 'new.GmI').read_bytes(), body)

    def test_valid_authorities(self):
        self.start()

        for authority in ('localhost', 'LOCALHOST', '%6cocalhost', '127.0.0.1',
                          'localhost:', f'localhost:{self.port}', 'localhost:65535',
                          '[::1]', f'[::1]:{self.port}', '[2001:db8::1]'):
            with self.subTest(authority=authority):
                self.assertEqual(self.request(f'gemini://{authority}/existing.gmi\r\n'.encode()),
                                 b'20 text/gemini\r\nORIGINAL')

    def test_invalid_authorities(self):
        self.start()

        for authority in ('', 'user@localhost', 'user:password@localhost', ':1965',
                          'localhost:banana', 'localhost:-1', 'localhost:+1965',
                          'localhost:0', 'localhost:65536', 'localhost:1965:1966',
                          '::1', '[::1', '[]', '[invalid]', '[::1]extra',
                          '[::1]:banana', 'local%host', 'local\\host'):
            for scheme in ('gemini', 'titan'):
                with self.subTest(authority=authority, scheme=scheme):
                    parameters = ';size=4;mime=text/gemini' if scheme == 'titan' else ''
                    header = f'{scheme}://{authority}/existing.gmi{parameters}\r\n'
                    response = self.request(header.encode())

                    self.assertTrue(response.startswith(b'59'), response)
                    self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')

    def test_encoded_gemini_paths(self):
        files = (
            ('space%20name.gmi', 'space name.gmi', b'SPACE'),
            ('caf%C3%A9.gmi', 'café.gmi', b'UNICODE'),
            ('part%3bsize=4.gmi', 'part;size=4.gmi', b'SEMICOLON'),
            ('part%3Fnext.gmi', 'part?next.gmi', b'QUESTION'),
            ('part%23name.gmi', 'part#name.gmi', b'HASH'),
            ('a+b.gmi', 'a+b.gmi', b'PLUS'),
            ('%2565xisting.gmi', '%65xisting.gmi', b'LITERAL'),
            ('directory%20name/%65xisting%2Egmi', 'directory name/existing.gmi', b'NESTED'),
        )

        for _, name, body in files:
            destination = self.content / name

            destination.parent.mkdir(exist_ok=True)
            destination.write_bytes(body)

        self.start()
        self.assertEqual(self.request(b'gemini://localhost/%65xisting.gmi\r\n'),
                         b'20 text/gemini\r\nORIGINAL')

        for encoded_path, _, body in files:
            with self.subTest(path=encoded_path):
                self.assertEqual(self.request(f'gemini://localhost/{encoded_path}\r\n'.encode()),
                                 b'20 text/gemini\r\n' + body)

    def test_encoded_upload_paths(self):
        (self.content / 'directory name').mkdir()
        self.start()

        for encoded_path, name in (
            ('%65xisting.gmi', 'existing.gmi'),
            ('space%20name.gmi', 'space name.gmi'),
            ('caf%c3%a9.gmi', 'café.gmi'),
            ('part%3Bsize=4.gmi', 'part;size=4.gmi'),
            ('part%3fnext.gmi', 'part?next.gmi'),
            ('part%23name.gmi', 'part#name.gmi'),
            ('%2565xisting.gmi', '%65xisting.gmi'),
            ('directory%20name/new.gmi', 'directory name/new.gmi'),
        ):
            with self.subTest(path=encoded_path):
                response = self.upload('/' + encoded_path, b'DATA')

                self.assertTrue(response.startswith(b'20'), response)
                self.assertEqual((self.content / name).read_bytes(), b'DATA')
                self.assertEqual(self.request(f'gemini://localhost/{encoded_path}\r\n'.encode()),
                                 b'20 text/gemini\r\nDATA')
                self.assertFalse((self.content / encoded_path).exists())

    def test_titan_query_is_not_a_parameter(self):
        self.start(TITAN_TOKEN='expected')

        response = self.request(
            b'titan://localhost/existing.gmi;size=4;mime=text/gemini;token=expected'
            b'?next=/missing.gmi;size=999;token=wrong\r\nDATA',
        )

        self.assertTrue(response.startswith(b'20'), response)
        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'DATA')

        response = self.request(
            b'titan://localhost/existing.gmi?size=4;mime=text/gemini;token=expected\r\nFAIL',
        )

        self.assertTrue(response.startswith(b'59'), response)
        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'DATA')

    def test_invalid_url_characters(self):
        self.start()

        for path in (b'/existing.gmi%', b'/existing.gmi%1', b'/existing.gmi%XZ',
                     b'/existing.gmi?bad=%', b'/existing.gmi?bad=%1',
                     b'/existing.gmi#fragment', b'/existing.gmi?next=#fragment',
                     b'/existing.gmi\\', b'/existing.gmi[', b'/existing.gmi ',
                     b'/existing.gmi\t', b'/existing.gmi\x01', b'/existing.gmi\x7f'):
            with self.subTest(path=path):
                response = self.request(b'gemini://localhost' + path + b'\r\n')

                self.assertTrue(response.startswith(b'59'), response)

    def test_encoded_traversal_and_separators(self):
        (self.content / 'folder').mkdir()
        (self.content / 'folder/existing.gmi').write_bytes(b'NESTED')
        self.start()

        for path in ('/%2e%2e/outside/index.gmi', '/.%2e/outside/index.gmi',
                     '/%2e./outside/index.gmi', '/%2E/existing.gmi',
                     '/folder%2fexisting.gmi', '/folder%2Fexisting.gmi',
                     '/folder%5cexisting.gmi', '/existing.gmi%00'):
            with self.subTest(path=path):
                self.assertFalse(self.request(f'gemini://localhost{path}\r\n'.encode()).startswith(b'20'))
                self.assertFalse(self.upload(path, b'CHANGED').startswith(b'20'))
                self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')
                self.assertEqual((self.content / 'folder/existing.gmi').read_bytes(), b'NESTED')
                self.assertEqual((self.directory / 'outside/index.gmi').read_bytes(), b'OUTSIDE')

        self.assertEqual(sorted(file.relative_to(self.content).as_posix()
                                for file in self.content.rglob('*') if file.is_file()),
                         ['existing.gmi', 'folder/existing.gmi', 'index.gmi'])

    def test_encoded_symlinks(self):
        (self.content / 'linked.gmi').symlink_to(self.directory / 'outside/index.gmi')
        (self.content / 'linked').symlink_to(self.directory / 'outside', target_is_directory=True)
        self.start()

        for path in ('/link%65d.gmi', '/link%65d/index.gmi'):
            with self.subTest(path=path):
                self.assertFalse(self.request(f'gemini://localhost{path}\r\n'.encode()).startswith(b'20'))
                self.assertFalse(self.upload(path, b'CHANGED').startswith(b'20'))
                self.assertEqual((self.directory / 'outside/index.gmi').read_bytes(), b'OUTSIDE')

    def test_configured_port_without_titan(self):
        self.start(TITAN='0')
        self.assertEqual(self.request(b'gemini://localhost/existing.gmi\r\n'),
                         b'20 text/gemini\r\nORIGINAL')
        self.assertTrue(self.upload('/existing.gmi', b'CHANGED').startswith(b'59'))

    def test_invalid_configured_port(self):
        for port in ('', '0', '-1', '65536', '+1965', '1965junk', ' 1965',
                     '99999999999999999999999999'):
            with self.subTest(port=port):
                environment = dict(self.environment, MAPLE_PORT=port)
                result = subprocess.run(
                    [str(self.binary)], cwd=self.directory, env=environment,
                    capture_output=True, timeout=CONFIGURATION_TIMEOUT_SECONDS,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'MAPLE_PORT must be an unsigned integer between 1 and 65535.',
                              result.stderr)

    def test_upload_traversal(self):
        self.start()

        response = self.upload('/../../outside/index.gmi', b'CHANGED')

        self.assertEqual((self.directory / 'outside/index.gmi').read_bytes(), b'OUTSIDE')
        self.assertTrue(response.startswith(b'50'))

    def test_index_traversal(self):
        self.start()
        self.assertNotIn(b'OUTSIDE', self.request(b'gemini://localhost/../../outside/\r\n'))

    def test_symlinks(self):
        (self.content / 'linked.gmi').symlink_to(self.directory / 'outside/index.gmi')
        (self.content / 'linked').symlink_to(self.directory / 'outside', target_is_directory=True)
        self.start()
        self.assertNotIn(b'OUTSIDE', self.request(b'gemini://localhost/linked.gmi\r\n'))
        self.assertNotIn(b'OUTSIDE', self.request(b'gemini://localhost/linked/\r\n'))
        self.assertTrue(self.upload('/linked.gmi', b'CHANGED').startswith(b'50'))
        self.assertTrue(self.upload('/linked/index.gmi', b'CHANGED').startswith(b'50'))
        self.assertTrue((self.content / 'linked.gmi').is_symlink())
        self.assertTrue((self.content / 'linked').is_symlink())
        self.assertEqual((self.directory / 'outside/index.gmi').read_bytes(), b'OUTSIDE')

    def test_new_upload_is_visible(self):
        self.start()
        self.upload('/new.gmi', b'NEW')
        self.assertEqual(self.request(b'gemini://localhost/new.gmi\r\n'), b'20 text/gemini\r\nNEW')

    def test_upload_preserves_leftovers_after_restart(self):
        self.start()

        leftovers = [self.content / f'.maple-upload-{self.process.pid}-{sequence}' for sequence in range(2)]

        for path in leftovers:
            path.write_bytes(b'LEFTOVER')

        response = self.upload('/existing.gmi', b'NEW')

        self.assertTrue(response.startswith(b'20'), response)
        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'NEW')

        for path in leftovers:
            self.assertEqual(path.read_bytes(), b'LEFTOVER')

    def test_missing_index(self):
        (self.content / 'empty').mkdir()
        self.start()
        self.assertTrue(self.request(b'gemini://localhost/empty/\r\n').startswith(b'51'))
        self.assertTrue(self.request(b'gemini://localhost/missing/\r\n').startswith(b'51'))

    def test_malformed_titan_keeps_server_alive(self):
        self.start()

        with self.connect() as connection:
            connection.sendall(b'titan://localhost/existing.gmi;size=3')

        time.sleep(SERVER_SETTLE_SECONDS)
        self.assertIsNone(self.process.poll())
        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')
        self.assertTrue(self.request(b'gemini://localhost/\r\n').startswith(b'20'))

    def test_strict_upload_size(self):
        self.start(TITAN_MAX_SIZE='4')

        for declared_size_bytes in ('5', '1junk', '-1', '99999999999999999999999999'):
            with self.subTest(size=declared_size_bytes):
                response = self.upload('/existing.gmi', b'OVERSIZED', declared_size_bytes=declared_size_bytes)

                self.assertTrue(response.startswith(b'59'))
                self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')

    def test_upload_uses_declared_size_across_tls_records(self):
        self.start(TITAN_MAX_SIZE='4')

        header = b'titan://localhost/existing.gmi;mime=text/gemini;size=4\r\n'
        payload = b'DATAEXTRA'

        for records in ((header + payload,), (header + payload[:4], payload[4:]),
                        (header + payload[:2], payload[2:])):
            with self.subTest(records=len(records), first_record_bytes=len(records[0])):
                (self.content / 'existing.gmi').write_bytes(b'ORIGINAL')

                incoming = ssl.MemoryBIO()
                outgoing = ssl.MemoryBIO()
                session = self.context.wrap_bio(incoming, outgoing, server_hostname='localhost')

                with socket.create_connection(('127.0.0.1', self.port), timeout=CONNECTION_TIMEOUT_SECONDS) as transport:
                    while True:
                        try:
                            session.do_handshake()

                            break
                        except ssl.SSLWantReadError:
                            transport.sendall(outgoing.read())

                            encrypted_bytes = transport.recv(RECEIVE_BUFFER_BYTES)

                            self.assertTrue(encrypted_bytes)
                            incoming.write(encrypted_bytes)

                    # Queue every TLS record before sending to avoid a race with the response.
                    for record in records:
                        session.write(record)

                    transport.sendall(outgoing.read())

                    response = bytearray()

                    while b'\r\n' not in response:
                        try:
                            chunk = session.read(RESPONSE_PREFIX_BYTES)
                        except ssl.SSLWantReadError:
                            try:
                                encrypted_bytes = transport.recv(RECEIVE_BUFFER_BYTES)
                            except ConnectionResetError:
                                # Unread surplus ciphertext can reset TCP when the server closes.
                                break

                            if not encrypted_bytes:
                                break

                            incoming.write(encrypted_bytes)

                            continue

                        if not chunk:
                            break

                        response.extend(chunk)

                    if response:
                        self.assertTrue(response.startswith(b'20'), response)

                self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'DATA')
                self.assertIsNone(self.process.poll())

    def test_empty_upload_ignores_surplus_bytes(self):
        self.start(TITAN_MAX_SIZE='0')

        response = self.upload('/existing.gmi', b'EXTRA', declared_size_bytes=0)

        self.assertTrue(response.startswith(b'20'))
        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'')

    def test_negative_configured_size(self):
        environment = dict(self.environment, TITAN='1', TITAN_MAX_SIZE='-1')
        result = subprocess.run([str(self.binary)], cwd=self.directory, env=environment,
                                capture_output=True, timeout=CONFIGURATION_TIMEOUT_SECONDS)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'TITAN_MAX_SIZE must be an unsigned integer.', result.stderr)

    def test_fragmented_request_and_body(self):
        self.start()
        self.assertEqual(self.request(b'gemini://local', b'host/existing.gmi\r', b'\n'),
                         b'20 text/gemini\r\nORIGINAL')

        response = self.request(b'titan://localhost/new.gmi;mime=text/gemini;size=4\r\n', b'DA', b'TA')

        self.assertTrue(response.startswith(b'20'))
        self.assertEqual((self.content / 'new.gmi').read_bytes(), b'DATA')

    def test_incomplete_upload_preserves_file(self):
        self.start()

        with self.connect() as connection:
            connection.sendall(b'titan://localhost/existing.gmi;mime=text/gemini;size=4\r\na')

        response_after_disconnect = self.request(b'gemini://localhost/existing.gmi\r\n')

        self.assertEqual(response_after_disconnect, b'20 text/gemini\r\nORIGINAL')
        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')

    def test_large_upload(self):
        body_size_bytes = 64 * 1024
        body = b'X' * body_size_bytes

        self.start(TITAN_MAX_SIZE=str(body_size_bytes))
        self.assertTrue(self.upload('/large.gmi', body).startswith(b'20'))
        self.assertEqual((self.content / 'large.gmi').read_bytes(), body)

    def test_wrong_token(self):
        self.start(TITAN_TOKEN='expected')
        self.assertTrue(self.upload('/existing.gmi', b'BAD', token='wrong').startswith(b'59'))
        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')

    def test_failed_write(self):
        self.start()
        self.assertTrue(self.upload('/missing/file.gmi', b'DATA').startswith(b'50'))

    def test_upload_replaces_without_following_hard_links(self):
        os.link(self.directory / 'outside/index.gmi', self.content / 'hardlink.gmi')
        self.start()
        self.assertTrue(self.upload('/hardlink.gmi', b'NEW').startswith(b'20'))
        self.assertEqual((self.content / 'hardlink.gmi').read_bytes(), b'NEW')
        self.assertEqual((self.directory / 'outside/index.gmi').read_bytes(), b'OUTSIDE')
        self.assertEqual(list(self.content.glob('.maple-upload-*')), [])

    def test_parameter_order_and_empty_upload(self):
        self.start(TITAN_TOKEN='expected')

        response = self.request(b'titan://localhost/empty.gmi;token=expected;size=0;mime=text/gemini\r\n')

        self.assertTrue(response.startswith(b'20'))
        self.assertEqual((self.content / 'empty.gmi').read_bytes(), b'')

    def test_duplicate_and_missing_parameters(self):
        self.start()

        for parameters in (b'size=1;size=1;mime=text/gemini', b'size=1',
                           b'mime=text/gemini', b'size=1;mime=text/plain',
                           b'size=1;mime=text/gemini;broken', b'size=1;mime=text/gemini;',
                           b'size=1;;mime=text/gemini'):
            with self.subTest(parameters=parameters):
                response = self.request(b'titan://localhost/existing.gmi;' + parameters + b'\r\nx')

                self.assertTrue(response.startswith(b'59'))
                self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')

    def test_invalid_headers(self):
        self.start()

        for header in (b'gemini://localhost/\n', b'gemini://localhost/\x00.gmi\r\n',
                       b'gemini://localhost/' + b'x' * 1024 + b'\r\n',
                       b'other://localhost/\r\n'):
            with self.subTest(header=header[:40]):
                self.assertTrue(self.request(header).startswith(b'59'))

    def test_nonregular_and_non_gemini_files(self):
        (self.content / 'directory.gmi').mkdir()
        os.mkfifo(self.content / 'pipe.gmi')
        (self.content / 'unsupported.txt').write_bytes(b'UNSUPPORTED')
        self.start()

        for path in ('/directory.gmi', '/pipe.gmi', '/unsupported.txt'):
            with self.subTest(path=path):
                self.assertTrue(self.request(f'gemini://localhost{path}\r\n'.encode()).startswith(b'51'))
                self.assertTrue(self.upload(path, b'BAD').startswith(b'50'))

    def test_idle_handshake_expires(self):
        self.start()

        with socket.create_connection(('127.0.0.1', self.port), timeout=IDLE_CONNECTION_TIMEOUT_SECONDS) as idle:
            start_time_seconds = time.monotonic()

            with self.connect(timeout_seconds=REQUEST_EXPIRY_TIMEOUT_SECONDS) as connection:
                self.assertGreaterEqual(time.monotonic() - start_time_seconds, MINIMUM_REQUEST_LIFETIME_SECONDS)
                self.assertEqual(idle.recv(1), b'')
                connection.sendall(b'gemini://localhost/\r\n')
                self.assertIn(b'INDEX', self.read_response(connection))

    def test_slow_header_has_absolute_deadline(self):
        fragment_interval_seconds = 0.5

        self.start()

        start_time_seconds = time.monotonic()
        fragments_sent = 0

        with self.connect(timeout_seconds=REQUEST_EXPIRY_TIMEOUT_SECONDS) as connection:
            connection.settimeout(fragment_interval_seconds)

            while time.monotonic() - start_time_seconds < REQUEST_EXPIRY_TIMEOUT_SECONDS:
                try:
                    connection.sendall(b'g')

                    fragments_sent += 1

                    self.assertEqual(connection.recv(RESPONSE_PREFIX_BYTES), b'')

                    break
                except socket.timeout:
                    continue
                except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                    break

        lifetime_seconds = time.monotonic() - start_time_seconds

        self.assertGreater(fragments_sent, 1)
        self.assertGreaterEqual(lifetime_seconds, MINIMUM_REQUEST_LIFETIME_SECONDS)
        self.assertLess(lifetime_seconds, REQUEST_EXPIRY_TIMEOUT_SECONDS)
        self.assertTrue(self.request(b'gemini://localhost/\r\n').startswith(b'20'))

    def test_stalled_upload_expires_without_truncation(self):
        self.start()

        with self.connect(timeout_seconds=TRANSFER_EXPIRY_TIMEOUT_SECONDS) as connection:
            start_time_seconds = time.monotonic()

            connection.sendall(b'titan://localhost/existing.gmi;mime=text/gemini;size=4\r\na')
            self.assertEqual(connection.recv(RESPONSE_PREFIX_BYTES), b'')
            self.assertGreaterEqual(time.monotonic() - start_time_seconds, MINIMUM_TRANSFER_LIFETIME_SECONDS)

        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')
        self.assertTrue(self.request(b'gemini://localhost/\r\n').startswith(b'20'))

    def test_progressing_upload_outlives_request_deadline(self):
        header_pause_seconds = 3
        body_pause_seconds = 9

        self.start()

        with self.connect(timeout_seconds=REQUEST_EXPIRY_TIMEOUT_SECONDS) as connection:
            connection.sendall(b'titan://localhost/existing.gmi;mime=text/gemini;size=4')
            time.sleep(header_pause_seconds)
            connection.sendall(b'\r\n')
            time.sleep(body_pause_seconds)
            connection.sendall(b'D')
            time.sleep(body_pause_seconds)
            connection.sendall(b'ATA')
            self.assertTrue(self.read_response(connection).startswith(b'20'))

        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'DATA')

    def test_shutdown_during_handshake(self):
        self.start()

        with socket.create_connection(('127.0.0.1', self.port), timeout=IDLE_CONNECTION_TIMEOUT_SECONDS):
            time.sleep(SHUTDOWN_SETTLE_SECONDS)
            self.process.send_signal(signal.SIGTERM)
            self.assertEqual(self.process.wait(timeout=PROCESS_EXIT_TIMEOUT_SECONDS), 0)

    def test_shutdown_during_upload(self):
        self.start()

        with self.connect() as connection:
            connection.sendall(b'titan://localhost/existing.gmi;mime=text/gemini;size=4\r\na')
            time.sleep(SHUTDOWN_SETTLE_SECONDS)
            self.process.send_signal(signal.SIGINT)
            self.assertEqual(self.process.wait(timeout=PROCESS_EXIT_TIMEOUT_SECONDS), 0)

        self.assertEqual((self.content / 'existing.gmi').read_bytes(), b'ORIGINAL')

    def test_large_download(self):
        body = bytes(range(256)) * 8192

        (self.content / 'large.gmi').write_bytes(body)
        self.start()
        self.assertEqual(self.request(b'gemini://localhost/large.gmi\r\n'),
                         b'20 text/gemini\r\n' + body)

    def test_stalled_download_expires(self):
        with (self.content / 'large.gmi').open('wb') as output:
            output.truncate(32 * 1024 * 1024)

        self.start()

        with self.connect(timeout_seconds=TRANSFER_EXPIRY_TIMEOUT_SECONDS) as connection:
            start_time_seconds = time.monotonic()

            connection.sendall(b'gemini://localhost/large.gmi\r\n')

            with connection.makefile('rb') as stream:
                self.assertEqual(stream.readline(), b'20 text/gemini\r\n')
                self.assertEqual(stream.read(1), b'\0')

            # Allow initial ciphertext buffering before the inactivity window begins.
            with self.connect(timeout_seconds=QUEUED_REQUEST_TIMEOUT_SECONDS) as second:
                self.assertGreaterEqual(time.monotonic() - start_time_seconds, MINIMUM_TRANSFER_LIFETIME_SECONDS)
                second.sendall(b'gemini://localhost/\r\n')
                self.assertIn(b'INDEX', self.read_response(second))

    def test_progressing_download_outlives_request_deadline(self):
        slow_reading_duration_seconds = 16
        read_chunk_bytes = 8192
        read_interval_seconds = 0.1

        # Exceed socket buffers so paced reads exercise the server's deadline.
        body = b'X' * (32 * 1024 * 1024)
        header = b'20 text/gemini\r\n'

        (self.content / 'large.gmi').write_bytes(body)
        self.start()

        with self.connect(timeout_seconds=REQUEST_EXPIRY_TIMEOUT_SECONDS) as connection:
            connection.sendall(b'gemini://localhost/large.gmi\r\n')

            response = bytearray()
            slow_reading_deadline_seconds = time.monotonic() + slow_reading_duration_seconds

            while time.monotonic() < slow_reading_deadline_seconds:
                chunk = connection.recv(read_chunk_bytes)

                self.assertTrue(chunk)
                response.extend(chunk)
                time.sleep(read_interval_seconds)

            response.extend(self.read_response(connection))

        self.assertEqual(len(response), len(header) + len(body))
        self.assertEqual(bytes(response), header + body)

    def test_clean_shutdown(self):
        self.start()
        self.process.send_signal(signal.SIGINT)
        self.assertEqual(self.process.wait(timeout=PROCESS_EXIT_TIMEOUT_SECONDS), 0)

if __name__ == '__main__':
    unittest.main()
