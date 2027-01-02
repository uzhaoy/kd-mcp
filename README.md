# KD-MCP

`kd-mcp` is an MCP (Model Context Protocol) server that drives `kd.exe` or WinDbg for Windows kernel debugging.

It runs on a Windows host and can automatically connect to and control kernel debugging sessions of a Windows guest VM over KDNET.

## Features

- Automatic KDNET connection
- kd.exe control
- WinDbg control
- State-file-based automatic connection
- Debugger command execution
- Debugger output collection
- `resume_for_winrm` to help WinRM retries while KD is at a break
- remoting-first hidden `kd.exe -server` owner
- disposable `kd.exe -remote` command client
- opening a visible remote client and best-effort Ctrl+Break
- hidden server log tail and local kd process listing
- current connection status query
- session teardown
- WinRM-MCP integration

## Architecture

KD-MCP always runs on the Windows host.

On the Windows guest, only KDNET kernel debugging needs to be enabled.

```text
Host Windows
  ├─ Codex / MCP Client
  ├─ kd-mcp
  ├─ kd.exe
  └─ WinDbg

Guest Windows VM
  ├─ Windows Kernel
  └─ KDNET Target
```

## Integration With WinRM-MCP

KD-MCP is recommended for use together with WinRM-MCP.

WinRM-MCP handles guest VM configuration and enabling KDNET, while KD-MCP handles the actual kernel debugger connection and control.

A typical workflow is as follows.

```text
1. Run WinRM-MCP
2. configure_kdnet()
3. Reboot the guest
4. Run KD-MCP
5. `start_from_state()`
6. `break_in()` if needed
7. KDNET connects
8. Start kernel debugging
```

When KD enters a break or breakpoint state, the guest kernel, scheduler, and network stack may stall. It is normal for WinRM to be unresponsive in this state.

If a WinRM operation times out or fails to connect while KD is at a break, it is safest to first call `resume_for_winrm` or `continue_go` to issue a `g` command, wait the default 5 seconds, and then confirm reconnection with WinRM-MCP's `wait_for_winrm`.

```text
1. kd-mcp: resume_for_winrm(session_id)
2. wait about 5 seconds
3. winrm-mcp: wait_for_winrm
4. retry WinRM operations
```

It can also be used standalone without WinRM. In that case the guest must already have KDNET configured, and you can call `start_kd(target="...")` directly with a target name defined under `kd.targets` in `config.yaml`.

## Multi-VM (Targets)

To debug multiple VMs concurrently, define a fixed target table under `kd.targets` in `config.yaml`. There is no global "selected target" state; every tool takes an explicit `target` argument (so parallel agents can work with different VMs at the same time).

```yaml
kd:
  targets:
    target1: { host: 192.0.2.10, kdnet_port: 50501, key: "9.8.7.6", server_port: 50601 }
    target2: { host: 192.0.2.11, kdnet_port: 50502, key: "5.6.7.8", server_port: 50602 }
```

- `kdnet_port`/`key`: KDNET values applied to the guest. The KDNET string is built as `net:port=<kdnet_port>,key=<key>` with no `target=` suffix (the port is unique per target, which is sufficient).
- `server_port`: the host-side `kd.exe -server` remoting port.
- On load, all `kdnet_port`/`server_port` values are checked to be unique across targets and not to collide with the legacy ports (50000/50055).
- If `target` is omitted, it is allowed only when there is exactly one target; otherwise an error is returned (including the list of valid names). You may also pass a target name as an existing `session_id` (the `session_id` returned by `start_kd` == the target name).
- Per-target files: `C:\mcp-state\kd-server-<target>.json` (server state), `C:\mcp-state\kd-session-<target>.json` (winrm-mcp state file), `C:\mcp-state\kd-work\<target>\{logs,scripts}`.
- `start_kd_server` refuses to start if that target's tracked pid is already running (unless `restart_existing`), and refuses if another target's (or the legacy server's) running server already uses the same kdnet/server ports.
- `start_from_state(target)` reads `kd-session-<target>.json` and errors if `guest_host`/`port` differ from the target table.
- `list_sessions`/`kd_server_status`/`health_check`/`list_kd_processes` report every target, and mark the existing `kd-server.json` as read-only `legacy`.
- `default_target`/`default_port`/`default_key`/`default_kdnet` remain only in the model so that old configs still load; they are unused.

## State File

WinRM-MCP's configure_kdnet() creates a state file. If you set `kdnet.state_file` in each VM's winrm-mcp config to `C:\mcp-state\kd-session-<target>.json`, then `start_from_state(target)` reads that file.

The state file contains the following information.

- Guest Host
- Host IP
- KDNET Port
- KDNET Key
- Creation time

KD-MCP uses this information to connect the debugger automatically. The current implementation also reflects `guest_host` in the target value passed to `kd.exe`.

The host IP lives on the WinRM-MCP side because it is the value needed when configuring KDNET on the guest with `bcdedit /dbgsettings net hostip:...`. For a standalone KD-MCP attach, the guest target, port, and key are usually enough.

The current default public API is a remoting-first design. That is, `start_kd()` and `start_from_state()` also launch a hidden `kd.exe -server -noio` owner, and actual command execution is handled by short-lived `kd.exe -remote` clients.

This design separates the MCP stdio transport from KD console ownership. Attaching an additional KD owner to the same KDNET target can conflict, so while a hidden owner is running it is safest not to start a separate direct `kd.exe -k ...` owner.

## Requirements

The host needs the following.

- Windows 10/11
- Windows Server
- Python 3.10 or later
- kd.exe or WinDbg
- Debugging Tools for Windows

The guest needs the following.

- Windows 10/11
- Windows Server
- A KDNET-capable kernel
- Network connectivity

## Installation

```powershell
git clone https://github.com/uzhaoy/kd-mcp.git
cd kd-mcp
.\scripts\install.ps1
```

After installation, configure the state file path and the debugger executable path.

## Configuration

KD-MCP reads a state file to configure the KDNET connection.

It typically uses the following information.

```json
{
  "schema": "winrm-kd-session-v1",
  "guest_host": "192.0.2.10",
  "host_ip": "169.254.0.1",
  "port": 50501,
  "key": "9.8.7.6"
}
```

WinRM-MCP and KD-MCP must use the same port, key, and state file.

`continue_wait_sec` is the default time that `continue_go` or `resume_for_winrm` waits after sending the `g` command.

```yaml
kd:
  continue_wait_sec: 5.0
  targets: {}   # see the Multi-VM section above
  remote_server: "127.0.0.1"
  server_state_file: "C:\\mcp-state\\kd-server.json"   # legacy (read-only); its parent directory is where per-target state files live
  workdir: "C:\\mcp-state\\kd-work"                    # the actual work directory is <workdir>\<target>
```

- `remote_server`: the host-side debugger remoting endpoint. Usually `127.0.0.1`.
- `server_port` (top-level kd setting): for the legacy single server. Targets use their own `server_port`.
- If needed, you can override with a raw KDNET string, e.g. `start_kd(target, kdnet="net:port=...,key=...")`.

## MCP Client Configuration

This MCP server runs as a local stdio-based MCP server.

The examples below assume the repository is installed at `C:\tools\kd-mcp`. Adjust the paths to your actual location.

### Claude Code

To register it per project in Claude Code, run the following from the project root.

```powershell
claude mcp add kd `
  --env KD_MCP_CONFIG="C:\tools\kd-mcp\config.yaml" `
  -- "C:\tools\kd-mcp\.venv\Scripts\kd-mcp.exe"
```

To register it in your user-wide configuration, use Claude Code's MCP scope option to add it at user scope.

```powershell
claude mcp add kd `
  --scope user `
  --env KD_MCP_CONFIG="C:\tools\kd-mcp\config.yaml" `
  -- "C:\tools\kd-mcp\.venv\Scripts\kd-mcp.exe"
```

If you configure `.mcp.json` manually, you can write it like this.

```json
{
  "mcpServers": {
    "kd": {
      "command": "C:\\tools\\kd-mcp\\.venv\\Scripts\\kd-mcp.exe",
      "env": {
        "KD_MCP_CONFIG": "C:\\tools\\kd-mcp\\config.yaml"
      }
    }
  }
}
```

After registering, restart Claude Code or refresh the MCP server list, then call `kd.health_check` to verify the configuration.

### Codex CLI

In Codex CLI, add the MCP server to your user configuration file.

An example location on Windows is as follows.

```text
%USERPROFILE%\.codex\config.toml
```

Add the following entry.

```toml
[mcp_servers.kd]
command = "C:\\tools\\kd-mcp\\.venv\\Scripts\\kd-mcp.exe"
env = { KD_MCP_CONFIG = "C:\\tools\\kd-mcp\\config.yaml" }
```

After restarting Codex CLI, check that the `kd` server appears in the MCP tool list.

Verify the configuration by calling the following tool first.

```text
kd.health_check
```

## Tools

### start_from_state

Reads the state file and starts the hidden remoting owner.

Most users can perform automatic connection through this. If the state file has `guest_host`, it is also reflected in the `kd.exe` connection arguments.

### start_kd

Starts the hidden remoting owner by specifying the port, key, and target values directly.

`target` is a name from `kd.targets`. `port`/`key`/`kdnet` are optional overrides; if omitted, `net:port=<kdnet_port>,key=<key>` is built from the target table values.

The returned `session_id` is the target name and points to that target's tracked remoting owner. The hidden owner uses `-noio`, so it does not expose a visible `kd>` prompt directly. Therefore success should be judged by `ready` or `startup_probe.status=="ok"`, not by `prompt_seen`.

### start_kd_server / start_kd_server_from_state

A mode that launches a hidden `kd.exe -server` owner and then controls it with `kd.exe -remote` clients.

The advantage of this mode is that the hidden owner stays up even if a person opens a visible remote client.

`start_kd_server(target=...)` also uses the target table values. All server/client tools (`kd_command`, `break_in`, `continue_go`, `resume_for_winrm`, `read_output`, `stop_kd`, `kd_server_command`, `kd_server_script`, `read_kd_server_log`, `open_remote_client`, `break_remote_client`, `stop_kd_server`) take the same `target` argument.

### kd_command

Sends a debugger command to kd.exe or WinDbg.

The current implementation uses marker injection on a disposable remote client to detect the end of output. If the target is still running, inspection commands may time out, so the recommended flow is to call `break_in()` first.

Examples are as follows.

```text
!process 0 0
lm
!thread
k
```

### break_in

Sends Ctrl+Break through a visible remote client attached to the tracked hidden owner.

In a break state the guest kernel and network stack may stall, so it can be normal for WinRM to time out.

If needed it opens a visible remote client automatically, and after the break it retries a short probe command a few times to re-check command-ready status.

### continue_go

Sends a `g` command to the KD session to resume guest execution.

If `wait_sec` is omitted, it waits for the `kd.continue_wait_sec` value from the config file before returning.

### resume_for_winrm

A helper to call when you need to use WinRM again while in a KD break or breakpoint state.

Internally it issues a `g` command, waits the default 5 seconds, and returns a result that recommends calling WinRM-MCP's `wait_for_winrm`.

### read_output

Returns the `-logo` log tail of the hidden owner.

### kd_server_command / kd_server_script

Attaches a disposable remote client to the hidden remoting server to run a command or script.

Long-running commands such as `g` may not return until the next break, so they can hit a timeout.

### kd_server_status / read_kd_server_log / list_kd_processes

Query the hidden remoting server's status, logs, and local `kd.exe`/`windbg.exe` processes.

### open_remote_client / break_remote_client

Opens a visible `kd.exe -remote` window, or sends a best-effort Ctrl+Break through that window.

This lets a person inspect things manually while the hidden server keeps session ownership.

### stop_kd

Terminates the tracked hidden owner.

### list_sessions

Returns the remoting owners of all targets, the read-only legacy `kd-server.json` entry, and any remaining legacy direct sessions.

## Common Commands

Commands frequently used during kernel debugging are as follows.

```text
!process 0 0
!thread
!handle
!pool
!pte
lm
k
r
```

WinDbg extension commands can also be used as needed.

## Troubleshooting

### Cannot connect to KDNET target

Check the following.

- Whether the KDNET settings were applied
- Whether the guest was rebooted
- Port number
- KDNET Key
- Firewall settings

### WinRM does not respond while KD is attached

If KD is merely connected, WinRM may still work.

But if KD is in a break state or stopped at a breakpoint at the `kd>` prompt, the guest kernel and network stack stall, so WinRM may not respond.

In that case, proceed in this order.

```text
1. resume_for_winrm(session_id)
2. wait about 5 seconds
3. winrm-mcp: wait_for_winrm
4. retry WinRM operations
```

`g` may not return the remote client until the next break. That is why `continue_go()` and `resume_for_winrm()` internally clean up the client after a short timeout and then only guarantee the wait time.

### Waiting to reconnect

The guest may still be rebooting, or the KDNET settings may not have been applied.

Check the following commands on the guest.

```powershell
bcdedit /dbgsettings
bcdedit /enum {current}
```

### State file not found

Check whether WinRM-MCP's configure_kdnet() created the state file.

The two MCP servers must use the same state file path.

### kd.exe -server bind fails (WSAEACCES / 10013)

After a host reboot, WinNAT/Hyper-V may reserve a range of TCP ports (for example 50060-50159), and a `server_port` within that range can fail to bind for `kd.exe -server`.

```powershell
netsh int ipv4 show excludedportrange protocol=tcp
```

Move `server_port` out of the reserved range (see the port selection note under "Lab VM configuration notes" below).

### host_ip keeps changing after reboot

If the KDNET `host_ip` is the host's Default Switch (APIPA) address, it can change every time the host reboots. Before running `configure_kdnet`, check the current host address and update `kdnet.host_ip` in the winrm-mcp config.

```powershell
Get-NetIPAddress -AddressFamily IPv4 | Where-Object InterfaceAlias -like '*Default Switch*'
```

## Lab VM configuration notes

To use a split "KDNET-only NIC + WinRM NIC" setup on a Hyper-V Gen2 + Windows Server 2025 guest, you must satisfy **all** four of the following. If any one is missing, KDNET will grab the WinRM NIC or the connection will not come up.

1. **Create the Default Switch NIC first.** VMBus synthetic NICs do not expose busparams, so KDNET cannot be pinned to a specific NIC. Adding the NIC intended for KDNET (Default Switch) first, so its MAC is smaller, steers KDNET's automatic selection to that NIC.
2. **Do not put a default gateway on the management (WinRM) NIC.** Give the WinRM NIC a static IP only and remove the default gateway (0.0.0.0/0). (Doing this alone without step 1 still fails — the two must be applied together.)
3. **Allow the KDNET port inbound on the host firewall.** The host's `vEthernet (Default Switch)` is usually on the Public profile, so inbound is blocked by default. Add a rule allowing the target `kdnet_port` (UDP) from remote `169.254.0.0/16`. Without the rule, even if the NIC is selected correctly it stalls at "Waiting to reconnect".
4. **Call resume before using WinRM on the same VM.** If KD is at a break, the guest kernel/network stalls and WinRM is unresponsive. Resume execution first with `resume_for_winrm` (or `continue_go`) before doing WinRM work.

Additional notes: to enable KDNET you must turn off guest Secure Boot (`bcdedit /dbgsettings net` is blocked by the Secure Boot policy). `server_port`/`kdnet_port` must be unique per target and should avoid the host's reserved port ranges (see WSAEACCES above) and the legacy ports (50000/50055).

## Security Notes

KDNET connection information should only be used in a trusted environment.

The state file contains debugging connection information, so it is a good idea to restrict access appropriately.

## License

MIT License
