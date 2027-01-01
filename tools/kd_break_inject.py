"""Send Ctrl+Break to a kd.exe -remote client by remote-thread injection.

Standalone replacement for the kd-mcp `break_in()` / `break_remote_client()` tools.

Those tools perform the same injection internally, but wrap it in
`subprocess.run(..., capture_output=True, timeout=8)`, which does not return once
the break lands; the call surfaces as an 8-second timeout even though the break
actually succeeded. Running the injection directly avoids that wrapper.

Usage:
    python kd_break_inject.py <client_pid>

Typical sequence:
    1. start_kd(kdnet="net:port=<P>,key=<K>")     # no target= parameter
    2. open_remote_client()                       # note the returned client_pid
    3. wait ~10s for the client to finish connecting
    4. python kd_break_inject.py <client_pid>
    5. kd_command("...")                          # target is now in [break]

Each step prints a timestamp so a genuine hang can be told apart from a
successful-but-silent break.
"""

import ctypes
import struct
import sys
import time

PROCESS_ALL_ACCESS = 0x1F0FFF
MEM_COMMIT_RESERVE = 0x3000
PAGE_EXECUTE_READWRITE = 0x40
MEM_RELEASE = 0x8000
CTRL_BREAK_EVENT = 1


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2

    pid = int(sys.argv[1])
    t0 = time.time()

    def stamp(msg: str) -> None:
        print("%8.3f  %s" % (time.time() - t0, msg), flush=True)

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetModuleHandleW.restype = ctypes.c_void_p
    k.GetProcAddress.restype = ctypes.c_void_p
    k.GetProcAddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    k.OpenProcess.restype = ctypes.c_void_p
    k.VirtualAllocEx.restype = ctypes.c_void_p
    k.CreateRemoteThread.restype = ctypes.c_void_p

    stamp("start, target pid %d" % pid)

    hmod = k.GetModuleHandleW("kernel32.dll")
    fn = k.GetProcAddress(hmod, b"GenerateConsoleCtrlEvent")
    if not fn:
        stamp("GetProcAddress failed, err=%d" % ctypes.get_last_error())
        return 4
    stamp("GenerateConsoleCtrlEvent at 0x%x" % fn)

    # x64: sub rsp,0x28; mov ecx,1; xor edx,edx; movabs rax,<fn>; call rax;
    #      add rsp,0x28; xor eax,eax; ret
    sc = bytearray([0x48, 0x83, 0xEC, 0x28,
                    0xB9, CTRL_BREAK_EVENT, 0x00, 0x00, 0x00,
                    0x33, 0xD2,
                    0x48, 0xB8])
    sc += struct.pack("<Q", fn)
    sc += bytearray([0xFF, 0xD0, 0x48, 0x83, 0xC4, 0x28, 0x33, 0xC0, 0xC3])

    hp = k.OpenProcess(PROCESS_ALL_ACCESS, False, pid)
    if not hp:
        stamp("OpenProcess failed, err=%d" % ctypes.get_last_error())
        return 4
    stamp("OpenProcess ok")

    mem = k.VirtualAllocEx(hp, None, len(sc), MEM_COMMIT_RESERVE, PAGE_EXECUTE_READWRITE)
    if not mem:
        stamp("VirtualAllocEx failed, err=%d" % ctypes.get_last_error())
        k.CloseHandle(ctypes.c_void_p(hp))
        return 4
    stamp("VirtualAllocEx ok")

    written = ctypes.c_size_t(0)
    k.WriteProcessMemory(hp, ctypes.c_void_p(mem), bytes(sc), len(sc), ctypes.byref(written))
    stamp("WriteProcessMemory wrote %d bytes" % written.value)

    ht = k.CreateRemoteThread(hp, None, 0, ctypes.c_void_p(mem), None, 0, None)
    if not ht:
        stamp("CreateRemoteThread failed, err=%d" % ctypes.get_last_error())
        k.VirtualFreeEx(hp, ctypes.c_void_p(mem), 0, MEM_RELEASE)
        k.CloseHandle(ctypes.c_void_p(hp))
        return 4
    stamp("CreateRemoteThread ok")

    rc = k.WaitForSingleObject(ctypes.c_void_p(ht), 5000)
    stamp("WaitForSingleObject rc=%d (0=signaled, 258=timeout)" % rc)

    code = ctypes.c_ulong(0)
    k.GetExitCodeThread(ctypes.c_void_p(ht), ctypes.byref(code))
    stamp("remote thread exit code=%d" % code.value)

    k.CloseHandle(ctypes.c_void_p(ht))
    k.VirtualFreeEx(hp, ctypes.c_void_p(mem), 0, MEM_RELEASE)
    k.CloseHandle(ctypes.c_void_p(hp))
    stamp("done, break should now be pending")
    return 0


if __name__ == "__main__":
    sys.exit(main())
