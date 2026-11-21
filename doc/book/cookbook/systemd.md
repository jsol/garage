+++
title = "Starting Garage with systemd"
weight = 15
+++

We make some assumptions for this systemd deployment. 

  - Your garage binary is located at `/usr/local/bin/garage`.

  - Your configuration file is located at `/etc/garage.toml`.

  - Your `garage.toml` must be set with  `metadata_dir=/var/lib/garage/meta` and `data_dir=/var/lib/garage/data`. This is mandatory to use `systemd` hardening feature [Dynamic User](https://0pointer.net/blog/dynamic-users-with-systemd.html). Note that in your host filesystem, Garage data will be held in `/var/lib/private/garage`.



Create a file named `/etc/systemd/system/garage.service`:

```toml
[Unit]
Description=Garage Data Store
After=network-online.target
Wants=network-online.target

[Service]
Environment='RUST_LOG=garage=info' 'RUST_BACKTRACE=1'
ExecStart=/usr/local/bin/garage server
StateDirectory=garage
DynamicUser=true
ProtectHome=true
NoNewPrivileges=true
LimitNOFILE=42000

[Install]
WantedBy=multi-user.target
```

**A note on hardening:** Garage will be run as a non privileged user, its user
id is dynamically allocated by systemd (set with `DynamicUser=true`). It cannot
access (read or write) home folders (`/home`, `/root` and `/run/user`), the
rest of the filesystem can only be read but not written, only the path seen as
`/var/lib/garage` is writable as seen by the service. Additionally, the process
can not gain new privileges over time.

For this to work correctly, your `garage.toml` must be set with
`metadata_dir=/var/lib/garage/meta` and `data_dir=/var/lib/garage/data`. This
is mandatory to use the DynamicUser hardening feature of systemd, which
autocreates these directories as virtual mapping. If the directory
`/var/lib/garage` already exists before starting the server for the first time,
the systemd service might not start correctly.  Note that in your host
filesystem, Garage data will be held in `/var/lib/private/garage`.

To start the service then automatically enable it at boot:

```bash
sudo systemctl start garage
sudo systemctl enable garage
```

To see if the service is running and to browse its logs:

```bash
sudo systemctl status garage
sudo journalctl -u garage
```

If you want to modify the service file, do not forget to run `systemctl daemon-reload`
to inform `systemd` of your modifications.

## Socket activation with a private network

For a **single-node** deployment, the files in `script/systemd/` provide a
systemd-owned S3 HTTP listener and `PrivateNetwork=yes`. The service's private
network namespace has only loopback, but it can accept connections through the
TCP socket created by systemd in the host network namespace.

Install the binary at `/usr/local/bin/garage`, then install the examples from
the repository root (systemd 249 or newer is required):

```bash
sudo install -m 0644 script/systemd/garage.socket script/systemd/garage.service /etc/systemd/system/
sudo install -m 0644 script/systemd/garage.toml /etc/garage.toml
sudo sh -c 'umask 077; openssl rand -hex 32 > /etc/garage-rpc-secret'
sudo systemctl daemon-reload
sudo systemctl enable --now garage.socket garage.service
```

Do not overwrite an existing deployment's configuration or RPC secret. The
service uses `--single-node` and replication factor 1, not a multi-node layout.
`LoadCredential` makes the root-owned secret available to the dynamic service
user without granting it access to the original secret file.

The socket unit uses `ListenStream=127.0.0.1:3900`, `FileDescriptorName=s3`,
and `Accept=no`. Garage selects it with `[s3_api] api_bind_addr = "systemd:s3"`.
Only listening TCP sockets (IPv4 or IPv6) are supported in this mode, not Unix
sockets. A missing, duplicate, incorrectly typed, or already consumed socket
causes an error; Garage never falls back to binding an address.

A reverse proxy in the **host** network namespace can connect to
`http://127.0.0.1:3900`. Terminate TLS at the proxy and preserve the original
`Host`, request path, and signed headers for S3 authentication. For a remote
load balancer, change `ListenStream` to an address reachable by the balancer
and apply appropriate host firewall rules.

RPC (`127.0.0.1:3901`) and admin HTTP (`127.0.0.1:3903`) bind normally, but
exist **only inside Garage's namespace**, not on the host's loopback interface.
The example's bind restrictions allow only those two TCP ports; they restrict
port numbers, not addresses. The configuration and private network provide
loopback isolation. Do not add `IPAddressDeny=any`: that may block traffic on
the inherited socket as well.

Private networking prevents reaching remote peers, discovery services, and
telemetry collectors, including collectors on the host's loopback interface.
Leave discovery and outbound tracing unconfigured. This setup is intentionally
unsuitable for multi-node operation.

### Accessing RPC with the CLI

Start the service first. With `nsenter` from util-linux, enter **only the network
namespace**, retaining the host filesystem so root can read Garage's state and
the original RPC secret:

```bash
pid=$(systemctl show --property=MainPID --value garage.service)
test "$pid" -gt 0 &&
  sudo nsenter --target "$pid" --net -- \
    /usr/local/bin/garage -c /etc/garage.toml \
    --rpc-secret-file /etc/garage-rpc-secret status
```

Replace `status` with other CLI commands to create keys, buckets, and
permissions. This requires root or equivalent namespace privileges. Do not
add `--mount` or `--user`; the command intentionally retains the host filesystem
and credentials. Retrieve the new PID after restarting the service.

The admin HTTP health endpoint is accessible similarly:

```bash
sudo nsenter --target "$pid" --net -- curl --fail http://127.0.0.1:3903/health
```

S3 remains accessible from the host without `nsenter`.

### Additional HTTP sockets

S3, K2V, admin HTTP, and website hosting all accept `systemd:<name>` in their
HTTP bind-address setting. For each additional endpoint, create a separate
socket unit with a unique `FileDescriptorName`, `Accept=no`, and
`Service=garage.service`. Add the unit to `Requires`, `After`, and `Sockets`
in `garage.service`, and enable it. Names select endpoints independently of
descriptor ordering. Never assign the same name to multiple endpoints.

Garage remains a long-running daemon, not an idle-exiting service. Stop both
`garage.socket` and `garage.service` to prevent incoming requests from
reactivating it. Restarting Garage leaves the systemd-owned listener intact,
but does not preserve established HTTP connections.

To test the integration after building Garage, run
`python3 script/systemd/test_socket_activation.py`. This requires curl with
SigV4 support. Add `GARAGE_TEST_SYSTEMD=1` to also test actual socket activation
and private networking using temporary user units; that test requires a user
systemd manager and permission to create and enter user/network namespaces.
