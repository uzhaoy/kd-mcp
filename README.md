# KD-MCP

`kd-mcp`는 Windows 커널 디버깅을 위해 `kd.exe` 또는 WinDbg를 제어하는 MCP(Model Context Protocol) 서버입니다.

이 프로젝트는 Windows 호스트에서 실행되며, KDNET을 통해 Windows 게스트 VM의 커널 디버깅 세션을 자동으로 연결하고 제어할 수 있습니다.

## Features

- KDNET 자동 연결
- kd.exe 제어
- WinDbg 제어
- 상태 파일 기반 자동 연결
- 디버거 명령 실행
- 디버거 출력 수집
- KD break 상태에서 WinRM 재시도를 돕는 `resume_for_winrm`
- remoting-first hidden `kd.exe -server` owner
- disposable `kd.exe -remote` command client
- visible remote client 열기 및 best-effort Ctrl+Break
- hidden server log tail 및 local kd process 조회
- 현재 연결 상태 조회
- 세션 종료
- WinRM-MCP 연동

## Architecture

KD-MCP는 항상 호스트 Windows에서 실행됩니다.

게스트 Windows에서는 KDNET 커널 디버깅만 활성화되어 있으면 됩니다.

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

KD-MCP는 WinRM-MCP와 함께 사용하는 것을 권장합니다.

WinRM-MCP는 게스트 VM 설정과 KDNET 활성화를 담당하고, KD-MCP는 실제 커널 디버거 연결과 제어를 담당합니다.

일반적인 작업 순서는 다음과 같습니다.

```text
1. WinRM-MCP 실행
2. configure_kdnet()
3. 게스트 재부팅
4. KD-MCP 실행
5. `start_from_state()`
6. 필요하면 `break_in()`
7. KDNET 연결
8. 커널 디버깅 시작
```

KD가 break 또는 breakpoint 상태에 들어가면 게스트 커널, 스케줄러, 네트워크 스택이 멈출 수 있습니다. 이 상태에서는 WinRM도 응답하지 않는 것이 정상입니다.

WinRM 작업이 timeout되거나 연결 실패가 발생하고 KD가 break 상태라면, 먼저 `resume_for_winrm` 또는 `continue_go`를 호출하여 `g` 명령을 실행하고 기본 5초 동안 기다린 뒤 WinRM-MCP의 `wait_for_winrm`으로 재연결을 확인하는 것이 안전합니다.

```text
1. kd-mcp: resume_for_winrm(session_id)
2. 약 5초 대기
3. winrm-mcp: wait_for_winrm
4. 이후 WinRM 작업 재시도
```

WinRM 없이 단독으로 사용할 수도 있습니다. 이 경우 guest는 이미 KDNET이 설정되어 있어야 하며, `config.yaml`의 `kd.targets`에 정의된 target 이름으로 `start_kd(target="...")`를 바로 호출하면 됩니다.

## Multi-VM (Targets)

여러 VM을 동시에 디버깅할 수 있도록 `config.yaml`의 `kd.targets`에 고정 target 표를 둡니다. 전역 "선택된 target" 상태는 없으며, 모든 tool은 명시적인 `target` 인자를 받습니다 (병렬 agent가 서로 다른 VM을 동시에 다룰 수 있도록).

```yaml
kd:
  targets:
    target1: { host: 192.0.2.10, kdnet_port: 50501, key: "9.8.7.6", server_port: 50601 }
    target2: { host: 192.0.2.11, kdnet_port: 50502, key: "5.6.7.8", server_port: 50602 }
```

- `kdnet_port`/`key`: guest에 설정되는 KDNET 값. KDNET 문자열은 `net:port=<kdnet_port>,key=<key>`로 만들며 `target=`은 붙이지 않습니다 (포트가 target마다 고유하므로 충분).
- `server_port`: host 쪽 `kd.exe -server` remoting 포트.
- 로드 시 모든 `kdnet_port`/`server_port`가 target 간에 고유한지, legacy 포트(50000/50055)와 겹치지 않는지 검사합니다.
- `target`이 생략되면 target이 정확히 하나일 때만 허용되고, 아니면 오류(유효한 이름 목록 포함)를 반환합니다. 기존 `session_id`에 target 이름을 넣어도 됩니다 (`start_kd`가 돌려주는 `session_id` == target 이름).
- target별 파일: `C:\mcp-state\kd-server-<target>.json`(서버 상태), `C:\mcp-state\kd-session-<target>.json`(winrm-mcp 상태 파일), `C:\mcp-state\kd-work\<target>\{logs,scripts}`.
- `start_kd_server`는 해당 target의 tracked pid가 실행 중이면 거부하고(`restart_existing` 제외), 다른 target(또는 legacy 서버)의 실행 중인 서버가 같은 kdnet/server 포트를 쓰면 거부합니다.
- `start_from_state(target)`은 `kd-session-<target>.json`을 읽고 `guest_host`/`port`가 target 표와 다르면 오류를 냅니다.
- `list_sessions`/`kd_server_status`/`health_check`/`list_kd_processes`는 모든 target을 보고하며, 기존 `kd-server.json`은 `legacy`로 읽기 전용 표시합니다.
- `default_target`/`default_port`/`default_key`/`default_kdnet`은 옛 설정이 로드되도록 모델에만 남아 있고 사용되지 않습니다.

## State File

WinRM-MCP의 configure_kdnet()는 상태 파일을 생성합니다. 각 VM용 winrm-mcp 설정의 `kdnet.state_file`을 `C:\mcp-state\kd-session-<target>.json`으로 두면 `start_from_state(target)`이 그 파일을 읽습니다.

상태 파일에는 다음 정보가 포함됩니다.

- Guest Host
- Host IP
- KDNET Port
- KDNET Key
- 생성 시각

KD-MCP는 이 정보를 사용하여 자동으로 디버거를 연결합니다. 현재 구현은 `guest_host`를 `kd.exe`의 target 값에도 반영합니다.

host IP는 guest에서 `bcdedit /dbgsettings net hostip:...`로 KDNET을 설정할 때 필요한 값이라 WinRM-MCP 쪽에 있습니다. KD-MCP 단독 attach에는 보통 guest target, port, key만 있으면 충분합니다.

현재 기본 공개 API는 remoting-first 구조입니다. 즉, `start_kd()`와 `start_from_state()`도 hidden `kd.exe -server -noio` owner를 띄우고, 실제 명령 실행은 short-lived `kd.exe -remote` 클라이언트로 처리합니다.

이 설계는 MCP stdio transport와 KD 콘솔 소유권을 분리하기 위한 것입니다. 같은 KDNET target에 다른 KD owner를 추가로 붙이면 충돌할 수 있으므로, hidden owner가 떠 있는 동안에는 별도의 direct `kd.exe -k ...` owner를 시작하지 않는 것이 안전합니다.

## Requirements

호스트에는 다음이 필요합니다.

- Windows 10/11
- Windows Server
- Python 3.10 이상
- kd.exe 또는 WinDbg
- Debugging Tools for Windows

게스트에는 다음이 필요합니다.

- Windows 10/11
- Windows Server
- KDNET 지원 커널
- 네트워크 연결 가능 환경

## Installation

```powershell
git clone https://github.com/uzhaoy/26_KD-MCP.git
cd 26_KD-MCP
.\scripts\install.ps1
```

설치 후 상태 파일 경로와 디버거 실행 경로를 설정합니다.

## Configuration

KD-MCP는 상태 파일을 읽어 KDNET 연결을 구성합니다.

일반적으로 다음 정보를 사용합니다.

```json
{
  "schema": "winrm-kd-session-v1",
  "guest_host": "192.0.2.10",
  "host_ip": "169.254.0.1",
  "port": 50501,
  "key": "9.8.7.6"
}
```

WinRM-MCP와 KD-MCP는 동일한 포트, 키, 상태 파일을 사용해야 합니다.

`continue_wait_sec`는 `continue_go` 또는 `resume_for_winrm`이 `g` 명령을 보낸 뒤 기다리는 기본 시간입니다.

```yaml
kd:
  continue_wait_sec: 5.0
  targets: {}   # 위 Multi-VM 절 참고
  remote_server: "127.0.0.1"
  server_state_file: "C:\\mcp-state\\kd-server.json"   # legacy (읽기 전용); 부모 디렉터리가 target별 상태 파일 위치
  workdir: "C:\\mcp-state\\kd-work"                    # 실제 작업 디렉터리는 <workdir>\<target>
```

- `remote_server`: host 쪽 debugger remoting endpoint. 일반적으로 `127.0.0.1`
- `server_port`(최상위 kd 설정): legacy 단일 서버용. target은 각자의 `server_port`를 사용
- 필요하면 `start_kd(target, kdnet="net:port=...,key=...")`처럼 raw KDNET 문자열로 override할 수 있습니다.

## MCP Client Configuration

이 MCP 서버는 stdio 기반 로컬 MCP 서버로 실행됩니다.

아래 예시는 레포지토리를 `C:\tools\26_KD-MCP`에 설치했다고 가정합니다. 실제 경로에 맞게 수정해야 합니다.

### Claude Code

Claude Code에서 프로젝트 단위로 등록하려면 프로젝트 루트에서 다음 명령을 실행합니다.

```powershell
claude mcp add kd `
  --env KD_MCP_CONFIG="C:\tools\26_KD-MCP\config.yaml" `
  -- "C:\tools\26_KD-MCP\.venv\Scripts\kd-mcp.exe"
```

사용자 전체 설정으로 등록하고 싶다면 Claude Code의 MCP scope 옵션을 사용하여 user scope로 추가합니다.

```powershell
claude mcp add kd `
  --scope user `
  --env KD_MCP_CONFIG="C:\tools\26_KD-MCP\config.yaml" `
  -- "C:\tools\26_KD-MCP\.venv\Scripts\kd-mcp.exe"
```

수동으로 `.mcp.json`을 사용하는 경우에는 다음처럼 작성할 수 있습니다.

```json
{
  "mcpServers": {
    "kd": {
      "command": "C:\\tools\\26_KD-MCP\\.venv\\Scripts\\kd-mcp.exe",
      "env": {
        "KD_MCP_CONFIG": "C:\\tools\\26_KD-MCP\\config.yaml"
      }
    }
  }
}
```

등록 후 Claude Code를 다시 시작하거나 MCP 서버 목록을 갱신한 뒤 `kd.health_check`를 호출해 설정을 확인합니다.

### Codex CLI

Codex CLI에서는 사용자 설정 파일에 MCP 서버를 추가합니다.

Windows 기준 설정 파일 위치 예시는 다음과 같습니다.

```text
%USERPROFILE%\.codex\config.toml
```

다음 항목을 추가합니다.

```toml
[mcp_servers.kd]
command = "C:\\tools\\26_KD-MCP\\.venv\\Scripts\\kd-mcp.exe"
env = { KD_MCP_CONFIG = "C:\\tools\\26_KD-MCP\\config.yaml" }
```

Codex CLI를 다시 시작한 뒤 MCP tool 목록에서 `kd` 서버가 보이는지 확인합니다.

설정 확인은 다음 tool을 먼저 호출하는 방식으로 진행합니다.

```text
kd.health_check
```

## Tools

### start_from_state

상태 파일을 읽어 hidden remoting owner를 시작합니다.

대부분의 사용자는 이 기능을 통해 자동 연결을 수행하면 됩니다. 상태 파일에 `guest_host`가 있으면 `kd.exe` 연결 인자에 같이 반영합니다.

### start_kd

포트, 키, 타겟 값을 직접 지정하여 hidden remoting owner를 시작합니다.

`target`은 `kd.targets`의 이름입니다. `port`/`key`/`kdnet`은 선택적 override이며, 생략하면 target 표의 값으로 `net:port=<kdnet_port>,key=<key>`를 만듭니다.

반환값의 `session_id`는 target 이름이며 해당 target의 tracked remoting owner를 가리킵니다. hidden owner는 `-noio`라서 visible `kd>` prompt를 직접 노출하지 않습니다. 따라서 성공 판정은 `prompt_seen`이 아니라 `ready` 또는 `startup_probe.status=="ok"` 기준으로 봐야 합니다.

### start_kd_server / start_kd_server_from_state

hidden `kd.exe -server` owner를 띄운 뒤 `kd.exe -remote` 클라이언트로 제어하는 mode입니다.

이 mode는 사람이 visible remote client를 열어도 hidden owner가 계속 유지되는 점이 장점입니다.

`start_kd_server(target=...)`도 target 표의 값을 사용합니다. 모든 서버/클라이언트 tool(`kd_command`, `break_in`, `continue_go`, `resume_for_winrm`, `read_output`, `stop_kd`, `kd_server_command`, `kd_server_script`, `read_kd_server_log`, `open_remote_client`, `break_remote_client`, `stop_kd_server`)은 같은 `target` 인자를 받습니다.

### kd_command

kd.exe 또는 WinDbg에 디버거 명령을 전달합니다.

현재 구현은 disposable remote client에 marker 주입 방식을 사용해 출력 종료를 판단합니다. target이 아직 running이면 inspection 명령이 timeout될 수 있으므로 먼저 `break_in()`을 호출하는 흐름을 권장합니다.

예시는 다음과 같습니다.

```text
!process 0 0
lm
!thread
k
```

### break_in

tracked hidden owner에 연결된 visible remote client를 통해 Ctrl+Break를 보냅니다.

break 상태에서는 게스트 커널과 네트워크 스택이 멈출 수 있으므로 WinRM이 timeout되는 것이 정상일 수 있습니다.

필요하면 visible remote client를 자동으로 열고, break 이후에는 짧은 probe command를 몇 차례 재시도해 command-ready 여부를 다시 확인합니다.

### continue_go

KD 세션에 `g` 명령을 보내 게스트 실행을 재개합니다.

`wait_sec` 값을 생략하면 설정 파일의 `kd.continue_wait_sec` 값만큼 기다린 뒤 반환합니다.

### resume_for_winrm

KD break 또는 bp 상태에서 WinRM을 다시 사용해야 할 때 호출하는 helper입니다.

내부적으로 `g` 명령을 실행하고 기본 5초 동안 기다린 뒤, WinRM-MCP의 `wait_for_winrm` 호출을 권장하는 결과를 반환합니다.

### read_output

hidden owner의 `-logo` 로그 tail을 반환합니다.

### kd_server_command / kd_server_script

hidden remoting server에 disposable remote client를 붙여 명령이나 스크립트를 실행합니다.

`g` 같은 long-running command는 다음 break 전까지 반환되지 않을 수 있으므로 timeout에 걸릴 수 있습니다.

### kd_server_status / read_kd_server_log / list_kd_processes

hidden remoting server의 상태, 로그, 로컬 `kd.exe`/`windbg.exe` 프로세스를 조회합니다.

### open_remote_client / break_remote_client

visible `kd.exe -remote` 창을 열거나, 그 창을 통해 best-effort Ctrl+Break를 보냅니다.

이 방식은 hidden server가 session owner를 유지한 채로 사람이 수동으로 들여다볼 수 있게 해 줍니다.

### stop_kd

tracked hidden owner를 종료합니다.

### list_sessions

모든 target의 remoting owner, 읽기 전용 legacy `kd-server.json` 항목, 남아 있는 legacy direct 세션 목록을 반환합니다.

## Common Commands

커널 디버깅 시 자주 사용하는 명령은 다음과 같습니다.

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

필요에 따라 WinDbg 확장 명령도 사용할 수 있습니다.

## Troubleshooting

### Cannot connect to KDNET target

다음을 확인합니다.

- KDNET 설정 적용 여부
- 게스트 재부팅 여부
- 포트 번호
- KDNET Key
- 방화벽 설정

### WinRM does not respond while KD is attached

KD가 단순히 연결되어 있는 상태라면 WinRM은 동작할 수 있습니다.

하지만 KD가 break 상태이거나 breakpoint에 걸려 `kd>` 프롬프트에서 멈춰 있으면 게스트 커널과 네트워크 스택이 멈추므로 WinRM이 응답하지 않을 수 있습니다.

이 경우 다음 순서로 처리합니다.

```text
1. resume_for_winrm(session_id)
2. 5초 정도 대기
3. winrm-mcp: wait_for_winrm
4. WinRM 작업 재시도
```

`g`는 next break 전까지 remote client가 반환되지 않을 수 있습니다. 그래서 `continue_go()`와 `resume_for_winrm()`은 내부적으로 short timeout 후 client를 정리하고, 이후 대기 시간만 보장하는 방식으로 동작합니다.

### Waiting to reconnect

게스트가 아직 재부팅 중이거나 KDNET 설정이 적용되지 않았을 수 있습니다.

게스트에서 다음 명령을 확인합니다.

```powershell
bcdedit /dbgsettings
bcdedit /enum {current}
```

### State file not found

WinRM-MCP의 configure_kdnet()가 상태 파일을 생성했는지 확인합니다.

두 MCP 서버가 동일한 상태 파일 경로를 사용해야 합니다.

### kd.exe -server bind fails (WSAEACCES / 10013)

호스트 재부팅 후 WinNAT/Hyper-V가 일정 TCP 포트 범위(예: 50060-50159)를 예약하면 그 범위의 `server_port`로 `kd.exe -server`가 바인드에 실패할 수 있습니다.

```powershell
netsh int ipv4 show excludedportrange protocol=tcp
```

예약 범위를 피해 `server_port`를 옮기면 됩니다(아래 "Lab VM configuration notes"의 포트 선택 참고).

### host_ip keeps changing after reboot

KDNET `host_ip`가 호스트 Default Switch(APIPA) 주소이면 호스트를 재부팅할 때마다 값이 바뀔 수 있습니다. `configure_kdnet`를 실행하기 전에 현재 호스트 주소를 확인하고 winrm-mcp 설정의 `kdnet.host_ip`를 갱신하세요.

```powershell
Get-NetIPAddress -AddressFamily IPv4 | Where-Object InterfaceAlias -like '*Default Switch*'
```

## Lab VM configuration notes

Hyper-V Gen2 + Windows Server 2025 게스트에서 "KDNET 전용 NIC + WinRM용 NIC"를 나누어 쓰려면 아래 네 가지를 **모두** 충족해야 합니다. 하나라도 빠지면 KDNET가 WinRM용 NIC를 가져가거나 연결이 되지 않습니다.

1. **Default Switch NIC를 먼저 만든다.** VMBus 합성 NIC는 busparams를 노출하지 않아 KDNET를 특정 NIC에 고정할 수 없습니다. KDNET 전용으로 쓸 NIC(Default Switch)를 먼저 추가해 MAC이 더 작게 만들면 KDNET의 자동 선택이 그 NIC로 가도록 유도됩니다.
2. **관리망(WinRM) NIC에는 기본 게이트웨이를 두지 않는다.** WinRM용 NIC는 정적 IP만 두고 기본 게이트웨이(0.0.0.0/0)를 제거합니다. (1번 없이 이것만 해도 실패합니다 — 둘을 함께 적용해야 합니다.)
3. **호스트 방화벽에서 KDNET 포트 인바운드를 허용한다.** 호스트의 `vEthernet (Default Switch)`는 보통 Public 프로파일이라 인바운드가 기본 차단됩니다. 대상 `kdnet_port`(UDP)에 대해 원격 `169.254.0.0/16` 허용 규칙을 추가하세요. 규칙이 없으면 NIC가 맞게 잡혀도 "Waiting to reconnect"에서 멈춥니다.
4. **같은 VM에 WinRM을 쓰기 전에 resume를 먼저 호출한다.** KD가 break 상태이면 게스트 커널/네트워크가 멈추어 WinRM이 무응답입니다. `resume_for_winrm`(또는 `continue_go`)로 먼저 실행을 재개한 뒤 WinRM 작업을 진행합니다.

보조 사항: KDNET를 켜려면 게스트 Secure Boot를 꺼야 합니다(`bcdedit /dbgsettings net`이 Secure Boot 정책에 막힘). `server_port`/`kdnet_port`는 target마다 고유해야 하며 호스트가 예약한 포트 범위(위 WSAEACCES 참고)와 레거시 포트(50000/50055)를 피하세요.

## Security Notes

KDNET 연결 정보는 신뢰할 수 있는 환경에서만 사용해야 합니다.

상태 파일에는 디버깅 연결 정보가 포함되어 있으므로 접근 권한을 적절히 제한하는 것이 좋습니다.

## License

MIT License
