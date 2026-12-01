# au RDP relay

Forward RDP from the Windows machine `au` to this Linux host over SSH.

## What was verified

- `ssh au` reaches `hzau\harry` on Windows 11 Pro, build 26300.
- The SSH session is elevated: High Mandatory Level, and `IsInRole(Administrator)` is `True`.
- RDP is enabled: `fDenyTSConnections=0`, `TermService` is running, and `3389` is listening.
- RDP requires NLA (`UserAuthentication=1`), TLS (`SecurityLayer=2`), and minimum encryption level 2.
- The built-in Remote Desktop firewall rules are disabled, and the Wi-Fi profile is Public.
  No firewall change is needed for this relay, and none is made.
- Direct LAN `192.168.31.127:3389` times out; the built-in RDP firewall rules are disabled, so the
  SSH tunnel is the usable path.
- Local `3389` is already `xrdp` on this host, so the relay uses `127.0.0.1:13389`.

## Install

User service, no sudo:

    cd /home/harry/projects/management/au-rdp-relay
    ./install.sh

System service, starts at boot and runs as the account that owns the SSH key:

    sudo ./install.sh --system

The system install uses `SUDO_USER` for the account. If you invoke it as root directly, set
`AU_RDP_USER=harry`.

The install script checks `ssh au` key access and that the local port is free, installs the unit,
starts it, and verifies the forwarded port accepts a TCP connection.

## Connect

Point an RDP client at `127.0.0.1:13389`. Remmina is installed on this host:

    remmina -c rdp://127.0.0.1:13389

Manual one-liner without the service:

    ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:13389:127.0.0.1:3389 au

## Status and removal

    systemctl --user status au-rdp-relay.service
    systemctl --user is-active au-rdp-relay.service
    ss -ltnp 'sport = :13389'
    ./uninstall.sh

For the system service:

    systemctl status au-rdp-relay.service
    sudo ./uninstall.sh --system

## Windows-side RDP commands

RDP is already enabled. If it needs to be re-enabled later, run these in the elevated SSH shell.
They do not touch the firewall:

    Set-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server' -Name fDenyTSConnections -Value 0
    Set-Service -Name TermService -StartupType Automatic
    Start-Service -Name TermService

Do not enable the Remote Desktop firewall rules for this setup. The tunnel reaches
`127.0.0.1:3389` on the Windows side, where the firewall does not block loopback traffic.

## Caveats

- `harry` is a Microsoft account (`PrincipalSource: MicrosoftAccount`). RDP authentication was
  not tested. Use the Microsoft account credentials; if the short name fails, try
  `MicrosoftAccount\<email>`.
- Windows 11 Pro permits one interactive session. Connecting with RDP will disconnect or lock the
  active console session.
- The relay listens on loopback only. Anyone who can use `127.0.0.1:13389` on this Linux host can
  reach the Windows RDP login prompt.
