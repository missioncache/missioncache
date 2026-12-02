"""Windows liveness + ancestry probes for the smoke-windows CI job.

These exercise the missioncache_db.proc backend and the claude-process walk on
real Windows - the code paths that no macOS/Linux run can reach and that two
independent reviews flagged as unverifiable without Windows hardware (the
SYNCHRONIZE access-right bug, the off-by-one-level walk that returned a live
plausible ancestor instead of claude, and a pid whose start token was readable
when it was recorded and is refused now).

Exits non-zero with a message on the first failure so the CI step fails loudly.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from missioncache_db import pid_alive, proc


def probe_process_alive_self() -> None:
    """The one-liner that catches the SYNCHRONIZE class: without the
    SYNCHRONIZE access right, WaitForSingleObject returns WAIT_FAILED for every
    live process and process_alive reads this very process as dead."""
    result = proc.process_alive(os.getpid())
    assert result is True, f"process_alive(self) returned {result!r}, expected True"
    print("OK: process_alive(self) is True")


def probe_parent_and_name_self() -> None:
    """Proves the Toolhelp32Snapshot name path resolves - name must not be None
    for a process that plainly exists."""
    ppid, name = proc.parent_and_name(os.getpid())
    assert name is not None, f"parent_and_name(self) name is None (ppid={ppid!r})"
    assert not name.lower().endswith(".exe"), f"name kept .exe suffix: {name!r}"
    print(f"OK: parent_and_name(self) = ({ppid!r}, {name!r})")


def probe_renamed_interpreter_walk(tmp: Path) -> None:
    """The end-to-end walk probe. resolve_claude_process_pid climbs from the
    CALLER upward looking for a process named claude, so the caller must be a
    GRANDCHILD whose parent is a claude-named process:

        this probe -> claude.exe (renamed python, the "spawner")
                          -> plain python grandchild (the "resolver")

    The resolver calls resolve_claude_process_pid(); its parent is claude.exe,
    so the walk must return claude.exe's pid EXACTLY.

    The exact-pid assertion is the point: the weaker is-not-None form passes
    against the off-by-one-level walk bug the review caught, which returns a
    live plausible ancestor (this probe process) instead of claude. Only the
    exact pid discriminates.
    """
    # Copy the BASE interpreter, not sys.executable: inside a venv the latter
    # is a shim that needs its pyvenv.cfg sibling, so a copy into a temp dir
    # dies with "No pyvenv.cfg file" before running a line. The base CPython
    # is self-contained and starts anywhere.
    base = getattr(sys, "_base_executable", None) or sys.executable
    fake = tmp / "claude.exe"
    shutil.copy2(Path(base), fake)

    db_path = str(Path(proc.__file__).resolve().parents[1])
    out_file = tmp / "resolved.txt"

    # Runs in the plain python grandchild: resolve and record the answer.
    resolver_code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, os.environ['MC_DB_PATH'])\n"
        "from missioncache_db import resolve_claude_process_pid\n"
        "Path(os.environ['MC_OUT']).write_text(str(resolve_claude_process_pid()), encoding='utf-8')\n"
    )
    # Runs in claude.exe (the spawner): launch the real-python grandchild and
    # wait, so claude.exe stays alive above the grandchild during the walk.
    spawner_code = (
        "import os, subprocess\n"
        "subprocess.run([os.environ['MC_REAL_PY'], '-c', os.environ['MC_RESOLVER']])\n"
    )
    env = dict(os.environ)
    env["MC_DB_PATH"] = db_path
    env["MC_OUT"] = str(out_file)
    env["MC_REAL_PY"] = sys.executable  # the real interpreter, not claude.exe
    env["MC_RESOLVER"] = resolver_code

    # Capture the spawner's output: when this probe fails, the reason is
    # almost always an interpreter startup error printed here, and losing it
    # turns a one-line diagnosis into another CI round trip.
    spawner = subprocess.Popen(
        [str(fake), "-c", spawner_code], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        output, _ = spawner.communicate(timeout=45)
    except subprocess.TimeoutExpired:
        spawner.kill()
        raise AssertionError("spawner (claude.exe) never finished")
    spawner_output = (output or b"").decode("utf-8", errors="replace").strip()

    assert out_file.exists() and out_file.read_text(encoding="utf-8").strip(), (
        "grandchild resolver never wrote its answer; "
        f"claude.exe exited {spawner.returncode} and said: {spawner_output or '(nothing)'}"
    )
    resolved = int(out_file.read_text(encoding="utf-8").strip())

    # The grandchild's parent IS claude.exe (spawner.pid); the walk must return
    # exactly that pid, not this probe process and not None.
    assert resolved == spawner.pid, (
        f"resolve_claude_process_pid() returned {resolved}, expected the "
        f"claude.exe pid {spawner.pid} - the walk stopped at the wrong ancestor"
    )
    print(f"OK: walk resolved claude.exe pid exactly ({resolved})")


def probe_refused_start_token() -> bool:
    """Rebuilds the reported state on a real Windows process: a pid whose
    start token was readable when it was recorded and is refused now.

        this probe -> child python (sleeps)
            1. read the child's token while it is an ordinary process
            2. deny Everyone on the child, through the handle Popen holds
            3. the token read is refused, the pid still reads as running,
               and pid_alive(pid, recorded token) must be None

    Building that state rests on guesses about the runner. When a guess is
    wrong the probe prints SKIP with the reason and returns: a runner that
    cannot build the state must not read as "the fix is broken", and must not
    block a release for it. A SKIP line in the job log means this path was
    NOT checked on Windows. Returns whether the check ran.
    """

    def skip(reason: str) -> bool:
        # The second line shows up as a warning on the workflow run's page.
        print(f"SKIP: refused-start-token state not built on this runner: {reason}")
        print(f"::warning::The refused-start-token probe did not run: {reason}")
        return False

    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.AdjustTokenPrivileges.argtypes = [
        wintypes.HANDLE, wintypes.BOOL, ctypes.c_void_p,
        wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    advapi32.AdjustTokenPrivileges.restype = wintypes.BOOL
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    convert.restype = wintypes.BOOL
    advapi32.SetKernelObjectSecurity.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
    advapi32.SetKernelObjectSecurity.restype = wintypes.BOOL

    # GUESS about the runner: the job runs elevated and may hold
    # SeDebugPrivilege enabled, which opens any process whatever its DACL.
    # Disable every privilege in this process's token first.
    token = wintypes.HANDLE()
    TOKEN_ADJUST_PRIVILEGES, TOKEN_QUERY = 0x0020, 0x0008
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(),
        TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY, ctypes.byref(token),
    ):
        return skip(f"OpenProcessToken failed, winerror {ctypes.get_last_error()}")
    if not advapi32.AdjustTokenPrivileges(token, True, None, 0, None, None):
        return skip(f"AdjustTokenPrivileges failed, winerror {ctypes.get_last_error()}")

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        recorded = None
        for _ in range(50):  # the child needs a moment to exist as a process
            recorded = proc.process_start_token(child.pid)
            if recorded:
                break
            time.sleep(0.1)
        assert recorded, "could not read the start token of an ordinary child process"
        assert pid_alive(child.pid, recorded) is True, (
            "an ordinary running child with its own token must read alive"
        )

        # Deny PROCESS_ALL_ACCESS (0x1fffff) to Everyone, protected DACL.
        # Popen's own handle predates this and keeps its rights, so kill()
        # and wait() below still work.
        sd = ctypes.c_void_p()
        if not convert("D:P(D;;0x1fffff;;;WD)", 1, ctypes.byref(sd), None):
            return skip(f"SDDL conversion failed, winerror {ctypes.get_last_error()}")
        DACL_SECURITY_INFORMATION = 0x4
        if not advapi32.SetKernelObjectSecurity(
            int(child._handle), DACL_SECURITY_INFORMATION, sd
        ):
            return skip(f"SetKernelObjectSecurity failed, winerror {ctypes.get_last_error()}")

        # Raw codes first: this line is the measurement nobody has yet.
        codes = {}
        for mask in (proc.PROCESS_QUERY_LIMITED_INFORMATION, proc.ALIVE_ACCESS_MASK):
            handle = proc._open_limited(child.pid, mask)
            codes[hex(mask)] = "opened" if handle else ctypes.get_last_error()
        print(f"INFO: OpenProcess on the locked child -> {codes}")

        if proc.process_start_token(child.pid) is not None:
            return skip(f"a process that denies Everyone can still be read here ({codes})")
        alive = proc.process_alive(child.pid)
        if alive is not True:
            return skip(
                f"the refused pid reads {alive!r}, not the reported True ({codes}), "
                "so the start-token rule is never reached"
            )
        verdict = pid_alive(child.pid, recorded)
        assert verdict is None, (
            f"pid_alive returned {verdict!r} for a pid whose recorded start "
            "token can no longer be read. It must be None: not proven alive "
            "(the stale-live-session bug) and not proven dead."
        )
        assert pid_alive(child.pid, None) is True, (
            "a record with no start token must keep reading alive"
        )
        print("OK: refused start token reads as unknown, not alive")
        return True
    finally:
        child.kill()
        child.wait(timeout=30)


def main() -> int:
    import tempfile

    probe_process_alive_self()
    probe_parent_and_name_self()
    if sys.platform == "win32":
        # The walk probe renames the interpreter to claude.exe. Only Windows
        # honors that: Toolhelp32's szExeFile is the filename, so the copy reads
        # as "claude". macOS/Linux `ps comm` reads the real Mach-O/ELF identity
        # and ignores the rename, so the probe cannot work there (and a real
        # claude ancestor would be found instead). This is the platform the
        # probe exists for anyway.
        with tempfile.TemporaryDirectory() as td:
            probe_renamed_interpreter_walk(Path(td))
        # Last: it switches off this process's privileges.
        if not probe_refused_start_token():
            print("liveness probes passed, EXCEPT the refused-start-token probe, which did not run")
            return 0
    else:
        print("SKIP: renamed-interpreter walk is win32-only (ps comm ignores the rename)")
    print("all liveness probes passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
