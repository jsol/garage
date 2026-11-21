"""Run with: python3 script/systemd/test_socket_activation.py [path/to/garage]."""

import http.client
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


BINARY = str(Path(sys.argv.pop(1) if len(sys.argv) > 1 else "target/debug/garage").resolve())
LAUNCH = """
import os, sys
fds = [os.dup(int(fd)) for fd in sys.argv[1].split(',')]
for target, fd in enumerate(fds, 3):
    os.dup2(fd, target, inheritable=True)
os.environ['LISTEN_PID'] = str(os.getpid())
os.environ['LISTEN_FDS'] = str(len(fds))
os.execv(sys.argv[2], sys.argv[2:])
"""


class SocketActivation(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="garage-activation-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.s3 = self.listener()
        self.admin = self.listener()
        self.web = self.listener()
        self.rpc = self.listener()
        self.rpc_port = self.rpc.getsockname()[1]
        self.rpc.close()
        self.config = self.root / "garage.toml"
        self.config.write_text(
            f'metadata_dir = "{self.root}/meta"\n'
            f'data_dir = "{self.root}/data"\n'
            'db_engine = "sqlite"\nreplication_factor = 1\n'
            f'rpc_secret = "{"ab" * 32}"\n'
            f'rpc_bind_addr = "127.0.0.1:{self.rpc_port}"\n'
            f'rpc_public_addr = "127.0.0.1:{self.rpc_port}"\n'
            '[s3_api]\napi_bind_addr = "systemd:s3"\ns3_region = "garage"\n'
            '[admin]\napi_bind_addr = "systemd:admin"\n'
            '[s3_web]\nbind_addr = "systemd:web"\n'
        )

    def listener(self, kind=socket.SOCK_STREAM):
        listener = socket.socket(socket.AF_INET, kind)
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        if kind == socket.SOCK_STREAM:
            listener.listen()
        return listener

    def start(self, listeners=None, names="web:s3:admin"):
        listeners = listeners or [self.web, self.s3, self.admin]
        log = open(self.root / "server.log", "a+")
        self.addCleanup(log.close)
        env = dict(
            os.environ, LISTEN_FDNAMES=names, RUST_LOG="garage=warn",
            GARAGE_DEFAULT_ACCESS_KEY="GK" + "ab" * 12,
            GARAGE_DEFAULT_SECRET_KEY="cd" * 32,
            GARAGE_DEFAULT_BUCKET="activation-test",
        )
        process = subprocess.Popen(
            [sys.executable, "-c", LAUNCH,
             ",".join(str(s.fileno()) for s in listeners), BINARY,
             "-c", str(self.config), "server", "--single-node", "--default-bucket"],
            env=env, pass_fds=[s.fileno() for s in listeners],
            stdout=log, stderr=log,
        )
        self.addCleanup(self.stop, process)
        return process

    def stop(self, process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                self.fail("Garage did not shut down gracefully")

    def request(self, listener, path="/", timeout=1):
        connection = http.client.HTTPConnection(*listener.getsockname(), timeout=timeout)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def ready(self, process):
        for _ in range(100):
            self.assertIsNone(process.poll(), (self.root / "server.log").read_text())
            try:
                if self.request(self.admin, "/health", timeout=0.1)[0] == 200:
                    return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.1)
        self.fail((self.root / "server.log").read_text())

    def test_http_cli_and_restart(self):
        for _ in range(2):
            process = self.start()
            self.ready(process)
            status, body = self.request(self.s3)
            self.assertEqual(status, 403, body)
            self.assertIn(b"AccessDenied", body)
            self.assertEqual(self.request(self.web)[0], 404)
            url = f"http://127.0.0.1:{self.s3.getsockname()[1]}/activation-test/object"
            curl = [
                "curl", "--fail", "--silent", "--show-error", "--max-time", "10",
                "--aws-sigv4", "aws:amz:garage:s3",
                "--user", "GK" + "ab" * 12 + ":" + "cd" * 32,
            ]
            put = subprocess.run(
                curl + ["--request", "PUT", "--data-binary", "socket activation", url],
                capture_output=True, timeout=15,
            )
            self.assertEqual(put.returncode, 0, put.stderr)
            get = subprocess.run(curl + [url], capture_output=True, timeout=15)
            self.assertEqual(get.returncode, 0, get.stderr)
            self.assertEqual(get.stdout, b"socket activation")
            cli = subprocess.run(
                [BINARY, "-c", str(self.config), "status"],
                capture_output=True, timeout=10,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.stop(process)
            self.assertEqual(process.returncode, 0)

    def test_missing_and_duplicate_names(self):
        for names in ["web:wrong:admin", "s3:s3:admin", "s3"]:
            with self.subTest(names=names):
                process = self.start(names=names)
                self.assertNotEqual(process.wait(timeout=10), 0)
        self.assertFalse((self.root / "meta").exists())

    def test_wrong_socket_type(self):
        udp = self.listener(socket.SOCK_DGRAM)
        process = self.start(listeners=[self.web, udp, self.admin])
        self.assertNotEqual(process.wait(timeout=10), 0)
        self.assertFalse((self.root / "meta").exists())

    def test_missing_activation_environment(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("LISTEN_")}
        result = subprocess.run(
            [BINARY, "-c", str(self.config), "server", "--single-node"],
            env=env, capture_output=True, timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"inherited socket", result.stderr)
        self.assertFalse((self.root / "meta").exists())

    def test_duplicate_endpoint_assignment(self):
        self.config.write_text(self.config.read_text().replace("systemd:admin", "systemd:s3"))
        process = self.start()
        self.assertNotEqual(process.wait(timeout=10), 0)
        self.assertIn("multiple HTTP endpoints", (self.root / "server.log").read_text())
        self.assertFalse((self.root / "meta").exists())

    @unittest.skipUnless(os.environ.get("GARAGE_TEST_SYSTEMD") == "1",
                         "Set GARAGE_TEST_SYSTEMD=1 to test a transient user service")
    def test_systemd_private_network(self):
        unit = "garage-activation-" + uuid.uuid4().hex[:10]
        port = self.s3.getsockname()[1]
        self.s3.close()
        admin_port = self.admin.getsockname()[1]
        self.admin.close()
        self.config.write_text(
            self.config.read_text().replace("systemd:admin", f"127.0.0.1:{admin_port}")
            .split("[s3_web]")[0]
        )
        self.addCleanup(
            subprocess.run, ["systemctl", "--user", "stop", unit + ".socket", unit + ".service"],
            check=False,
        )
        subprocess.run(
            ["systemd-run", "--user", "--unit=" + unit,
             "--socket-property=ListenStream=127.0.0.1:" + str(port),
             "--socket-property=FileDescriptorName=s3", "--property=PrivateNetwork=yes",
             BINARY, "-c", str(self.config), "server", "--single-node"],
            check=True, timeout=10,
        )
        for _ in range(100):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.2)
            try:
                connection.request("GET", "/")
                response = connection.getresponse()
                response.read()
                self.assertEqual(response.status, 403)
                break
            except (OSError, http.client.HTTPException):
                time.sleep(0.1)
            finally:
                connection.close()
        else:
            self.fail("No HTTP response from systemd service")
        pid = subprocess.check_output(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value", unit + ".service"],
            text=True, timeout=10,
        ).strip()
        self.assertNotEqual(os.readlink("/proc/self/ns/net"), os.readlink(f"/proc/{pid}/ns/net"))
        # User services create a user namespace too; retain credentials when entering it.
        cli = subprocess.run(
            ["nsenter", "--target", pid, "--preserve-credentials", "--user", "--net", "--",
             BINARY, "-c", str(self.config), "status"],
            capture_output=True, timeout=10,
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        for hidden_port in [self.rpc_port, admin_port]:
            with socket.socket() as client:
                self.assertNotEqual(client.connect_ex(("127.0.0.1", hidden_port)), 0)
        subprocess.run(["systemctl", "--user", "restart", unit + ".service"],
                       check=True, timeout=20)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 403)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
