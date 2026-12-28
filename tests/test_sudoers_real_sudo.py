"""The nmcli sudoers drop-in against a real sudo, in containers.

The drop-in under ``agent/tests/fixtures/sudoers-nmcli`` is the text the agent
renders (a Rust test holds the two equal). Here it is put into a container with
a real sudo, and each command the fabric setup runs is run as an unprivileged
user through ``sudo -n``: it must be allowed, and the same command with one more
property, another profile, or a second command must be refused. A sudo older
than 1.9.10 cannot read the rules, which is why the agent writes no nmcli
drop-in there.

Needs podman and network access to pull the images, so it runs only when
``SPARK_PULSE_SUDO_CONTAINERS=1``.
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURE = (
    Path(__file__).parent.parent / "agent" / "tests" / "fixtures" / "sudoers-nmcli"
)

pytestmark = pytest.mark.skipif(
    os.environ.get("SPARK_PULSE_SUDO_CONTAINERS") != "1",
    reason="set SPARK_PULSE_SUDO_CONTAINERS=1 (podman needed); the sudoers workflow does",
)

CHECK = r"""
#!/bin/sh
# Runs inside a container: installs sudo, the stub nmcli and the drop-in, then
# runs each command as an unprivileged user through `sudo -n`.
set -u
if command -v apt-get >/dev/null; then apt-get update -qq >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq sudo >/dev/null 2>&1
elif command -v dnf >/dev/null; then dnf install -y -q sudo util-linux >/dev/null 2>&1; fi
mkdir -p /usr/bin
printf '#!/bin/sh\necho "ran nmcli $*"\n' > /usr/bin/nmcli; chmod 755 /usr/bin/nmcli
useradd -m spark 2>/dev/null || adduser -D spark
sudo -V | head -1
cp /work/sudoers-nmcli /etc/sudoers.d/spark-pulse-agent-nmcli; chmod 440 /etc/sudoers.d/spark-pulse-agent-nmcli
if ! visudo -cf /etc/sudoers.d/spark-pulse-agent-nmcli >/dev/null 2>&1; then echo "VISUDO REJECTED"; exit 0; fi
as_spark() { if command -v su >/dev/null; then su spark -s /bin/sh -c "$1"; else setpriv --reuid=spark --regid=spark --init-groups env HOME=/home/spark sh -c "$1"; fi; }
U=0123abcd-4567-89ef-0123-456789abcdef
P="ipv4.method manual ipv4.addresses 10.0.0.2/24 ipv6.method disabled 802-3-ethernet.mtu 9000 connection.autoconnect yes"
t() { want=$1; shift; if as_spark "sudo -n /usr/bin/nmcli $*" >/dev/null 2>&1; then got=allowed; else got=refused; fi
  [ "$got" = "$want" ] && echo "ok $want: $*" || echo "WRONG (wanted $want, got $got): $*"; }
t allowed connection modify uuid $U connection.autoconnect no
t allowed connection down uuid $U
t allowed connection modify spark-pulse-enp1s0f0np0 $P
t allowed connection add type ethernet con-name spark-pulse-enp1s0f0np0 ifname enp1s0f0np0 $P
t allowed connection up spark-pulse-enp1s0f0np0
t refused connection modify uuid $U connection.autoconnect no ipv4.dns 1.1.1.1
t refused connection modify spark-pulse-enp1s0f0np0 $P ipv4.gateway 10.0.0.1
t refused connection add type ethernet con-name spark-pulse-eth0 ifname eth0 $P 802-1x.eap tls
t refused connection modify uuid $U connection.autoconnect no "\;" id
t refused connection down uuid $U extra
t refused connection up "Wired connection 1"
t refused connection up other-profile
t refused connection modify "Wired connection 1" $P
t refused connection delete uuid $U
t refused device wifi connect x
t refused connection modify spark-pulse-eth0 ipv4.method manual ipv4.addresses 10.0.0.2/24 ipv6.method disabled 802-3-ethernet.mtu 9000 connection.autoconnect yes connection.autoconnect yes
t refused connection add type bridge con-name spark-pulse-br0 ifname br0 $P

"""

#: image, and whether its sudo reads the rules: 1.9.10 and later does; an older
#: one does not (Debian 11 rejects the file, Ubuntu 22.04 takes it and allows
#: nothing), and neither does sudo-rs (0.2.8 on Ubuntu 25.10 takes it and allows
#: nothing, 0.2.13 on Ubuntu 26.04 rejects it).
IMAGES = [
    ("ubuntu:24.04", True),
    ("debian:12", True),
    ("fedora:latest", True),
    ("ubuntu:22.04", False),
    ("debian:11", False),
    ("ubuntu:25.10", False),
    ("ubuntu:26.04", False),
]


def test_podman_is_there_when_the_containers_are_asked_for():
    # A run that was asked for must not pass by skipping everything.
    assert shutil.which("podman"), "SPARK_PULSE_SUDO_CONTAINERS=1 needs podman"


@pytest.mark.parametrize(("image", "reads_regex"), IMAGES)
def test_each_command_is_allowed_and_nothing_else(tmp_path, image, reads_regex):
    shutil.copy(FIXTURE, tmp_path / "sudoers-nmcli")
    (tmp_path / "check.sh").write_text(CHECK)
    run = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "-v",
            f"{tmp_path}:/work:ro,Z",
            image,
            "sh",
            "/work/check.sh",
        ],
        capture_output=True,
        text=True,
        timeout=600,
        # The suite points HOME at a scratch directory; podman finds its
        # machine through the real one.
        env={**os.environ, "HOME": pwd.getpwuid(os.getuid()).pw_dir},
    )
    lines = run.stdout.splitlines()
    wrong = [line for line in lines if line.startswith("WRONG")]
    allowed = [line for line in lines if line.startswith("ok allowed")]
    refused = [line for line in lines if line.startswith("ok refused")]
    if reads_regex:
        assert not wrong and "VISUDO REJECTED" not in run.stdout, (
            run.stdout + run.stderr
        )
        assert len(allowed) == 5 and len(refused) == 12, (
            run.returncode,
            run.stdout,
            run.stderr,
        )
    else:
        # The rules are not understood: nothing is allowed, and that is why no
        # drop-in is written for such a machine.
        assert not allowed, run.stdout
