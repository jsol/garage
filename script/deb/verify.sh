#!/bin/sh
set -eu

garage --version
test "$(stat -c %a /)" = 755
systemd-analyze verify /usr/lib/systemd/system/garage.socket /usr/lib/systemd/system/garage.service
test "$(stat -c %a /etc/garage-rpc-secret)" = 600
test "$(stat -c %u /etc/garage-rpc-secret)" = 0
grep -Eq '^[0-9a-f]{64}$' /etc/garage-rpc-secret
test -f /etc/garage.toml
test ! -e /etc/systemd/system/sockets.target.wants/garage.socket
test ! -e /etc/systemd/system/multi-user.target.wants/garage.service
dpkg -i /out/*.deb
test ! -e /etc/systemd/system/sockets.target.wants/garage.socket
test ! -e /etc/systemd/system/multi-user.target.wants/garage.service
systemctl --root=/ enable garage.socket garage.service
secret=$(cat /etc/garage-rpc-secret)
printf '\n# Local configuration survives upgrades.\n' >> /etc/garage.toml
dpkg -i /out/*.deb
test "$(cat /etc/garage-rpc-secret)" = "$secret"
grep -q 'Local configuration survives upgrades' /etc/garage.toml
test -L /etc/systemd/system/sockets.target.wants/garage.socket
test -L /etc/systemd/system/multi-user.target.wants/garage.service
systemctl --root=/ disable garage.socket garage.service
dpkg -i /out/*.deb
test ! -e /etc/systemd/system/sockets.target.wants/garage.socket
test ! -e /etc/systemd/system/multi-user.target.wants/garage.service
systemctl --root=/ enable garage.socket garage.service
install -d /var/lib/garage
printf 'preserve data\n' > /var/lib/garage/package-test
dpkg --remove garage
test ! -e /etc/systemd/system/sockets.target.wants/garage.socket
test ! -e /etc/systemd/system/multi-user.target.wants/garage.service
test -f /etc/garage-rpc-secret
dpkg --purge garage
test ! -e /etc/garage.toml
test ! -e /etc/garage-rpc-secret
test -f /var/lib/garage/package-test
