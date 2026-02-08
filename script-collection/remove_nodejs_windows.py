#!/usr/bin/env python3
"""
Completely remove Node.js from Windows.

Based on the high-voted Stack Overflow checklist:
https://stackoverflow.com/questions/20711240/how-to-completely-remove-node-js-from-windows

What this script does:
1) Admin self-elevation by default (disable with --no-elevate).
2) Cleans npm cache (best effort).
3) Tries to uninstall Node.js entries from Windows Uninstall registry.
4) Kills common node-related processes.
5) Removes known leftover files/folders.
6) Removes Node/npm paths from user + machine PATH (machine needs admin).
7) Uses `where node` / `where npm` / `where npx` to find and remove leftovers.

Run examples:
  python remove_nodejs_windows.py --dry-run
  python remove_nodejs_windows.py
  python remove_nodejs_windows.py --no-yes --no-elevate
  python remove_nodejs_windows.py --yes --elevate
  python remove_nodejs_windows.py --yes --include-nvm --elevate
"""

from __future__ import annotations

import argparse
import ctypes
import glob
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

try:
    import winreg
except ImportError:
    winreg = None


@dataclass
class ResultCounters:
    removed: int = 0
    skipped: int = 0
    failed: int = 0
    path_updates: int = 0
    uninstall_attempts: int = 0
    uninstall_success: int = 0


def is_windows() -> bool:
    return os.name == "nt"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevate_self(extra_args: List[str]) -> bool:
    quoted_args = " ".join(f'"{arg}"' if " " in arg else arg for arg in extra_args)
    ret = ctypes.windll.shell32.ShellExecuteW(
        None,
        "runas",
        sys.executable,
        quoted_args,
        None,
        1,
    )
    return ret > 32


def run_command(
    cmd: List[str],
    *,
    dry_run: bool,
    shell: bool = False,
    timeout: int = 120,
) -> Tuple[int, str, str]:
    printable = " ".join(cmd) if not shell else cmd[0]
    print(f"[CMD] {printable}")
    if dry_run:
        return 0, "", ""
    try:
        completed = subprocess.run(
            cmd if not shell else cmd[0],
            shell=shell,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        stdout = (completed.stdout or "").strip()
        stderr = (completed.stderr or "").strip()
        return completed.returncode, stdout, stderr
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired as exc:
        return 124, (exc.stdout or "").strip(), f"Timed out: {exc}"
    except Exception as exc:
        return 1, "", str(exc)


def read_reg_string(key: "winreg.HKEYType", name: str) -> Optional[str]:
    try:
        value, _ = winreg.QueryValueEx(key, name)
        if isinstance(value, str):
            return value
    except OSError:
        return None
    return None


def iter_uninstall_entries(include_nvm: bool) -> Iterable[Dict[str, str]]:
    if winreg is None:
        return []

    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]

    entries: List[Dict[str, str]] = []
    for root, subpath in roots:
        try:
            with winreg.OpenKey(root, subpath, 0, winreg.KEY_READ) as uninstall_key:
                sub_count, _, _ = winreg.QueryInfoKey(uninstall_key)
                for idx in range(sub_count):
                    try:
                        sub_name = winreg.EnumKey(uninstall_key, idx)
                    except OSError:
                        continue
                    try:
                        with winreg.OpenKey(uninstall_key, sub_name, 0, winreg.KEY_READ) as app_key:
                            display_name = read_reg_string(app_key, "DisplayName") or ""
                            uninstall_string = read_reg_string(app_key, "UninstallString") or ""
                            quiet_uninstall = read_reg_string(app_key, "QuietUninstallString") or ""
                            publisher = read_reg_string(app_key, "Publisher") or ""
                            if not should_target_app(display_name, publisher, include_nvm):
                                continue
                            entries.append(
                                {
                                    "display_name": display_name,
                                    "uninstall": uninstall_string,
                                    "quiet_uninstall": quiet_uninstall,
                                    "subkey": sub_name,
                                    "path": subpath,
                                }
                            )
                    except OSError:
                        continue
        except OSError:
            continue
    return entries


def should_target_app(display_name: str, publisher: str, include_nvm: bool) -> bool:
    name = (display_name or "").strip().lower()
    pub = (publisher or "").strip().lower()
    if not name:
        return False

    if "node.js" in name:
        return True
    if re.search(r"\bnodejs\b", name):
        return True
    if name in {"node", "npm"}:
        return True
    if include_nvm and ("nvm for windows" in name or (name.startswith("nvm") and "windows" in name)):
        return True
    if include_nvm and "corey butler" in pub and "nvm" in name:
        return True
    return False


def normalize_uninstall_command(cmd: str) -> str:
    cleaned = (cmd or "").strip()
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if "msiexec" not in lower:
        return cleaned

    guid_match = re.search(r"(\{[0-9a-fA-F\-]{36}\})", cleaned)
    if guid_match:
        guid = guid_match.group(1)
        return f'msiexec.exe /x {guid} /qn /norestart'

    if re.search(r"\.msi(\s|$)", cleaned, flags=re.IGNORECASE):
        if "/x" in lower or "/uninstall" in lower:
            if "/qn" not in lower and "/quiet" not in lower:
                cleaned += " /qn /norestart"
            return cleaned
        return f'msiexec.exe /x {cleaned} /qn /norestart'

    if "/x" not in lower and "/uninstall" not in lower:
        cleaned = re.sub(r"/i\b", "/x", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"/I\b", "/x", cleaned, flags=re.IGNORECASE)
    if "/qn" not in cleaned.lower() and "/quiet" not in cleaned.lower():
        cleaned += " /qn /norestart"
    return cleaned


def remove_path(path: str, counters: ResultCounters, dry_run: bool) -> None:
    expanded = os.path.expandvars(os.path.expanduser(path))
    target = Path(expanded)
    if not target.exists() and not target.is_symlink():
        counters.skipped += 1
        print(f"[SKIP] Not found: {target}")
        return

    print(f"[DEL] {target}")
    if dry_run:
        counters.removed += 1
        return
    try:
        if target.is_symlink() or target.is_file():
            target.unlink(missing_ok=True)
        elif target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink(missing_ok=True)
        counters.removed += 1
    except Exception as exc:
        counters.failed += 1
        print(f"[FAIL] {target}: {exc}")


def remove_glob(pattern: str, counters: ResultCounters, dry_run: bool) -> None:
    expanded = os.path.expandvars(os.path.expanduser(pattern))
    matches = glob.glob(expanded)
    if not matches:
        counters.skipped += 1
        print(f"[SKIP] No match: {expanded}")
        return
    for match in matches:
        remove_path(match, counters, dry_run)


def collect_candidate_paths(include_nvm: bool) -> Tuple[List[str], List[str]]:
    single_paths = [
        r"%ProgramFiles%\nodejs",
        r"%ProgramFiles(x86)%\nodejs",
        r"%AppData%\npm",
        r"%AppData%\npm-cache",
        r"%LocalAppData%\npm-cache",
        r"%LocalAppData%\node-gyp",
        r"%UserProfile%\.npmrc",
        r"%UserProfile%\npmrc",
        r"%UserProfile%\.node-gyp",
    ]
    glob_patterns = [
        r"%LocalAppData%\Temp\npm-*",
    ]
    if include_nvm:
        single_paths.extend(
            [
                r"%AppData%\nvm",
                r"%LocalAppData%\nvm",
                r"%ProgramFiles%\nvm",
                r"%NVM_HOME%",
                r"%NVM_SYMLINK%",
            ]
        )
    return single_paths, glob_patterns


def clean_with_where(counters: ResultCounters, dry_run: bool) -> None:
    for exe in ("node", "npm", "npx"):
        rc, out, err = run_command(["where", exe], dry_run=dry_run)
        if dry_run and rc == 0:
            continue
        if rc != 0:
            if err:
                print(f"[INFO] where {exe}: {err}")
            continue
        for line in out.splitlines():
            found = line.strip().strip('"')
            if not found:
                continue
            remove_path(found, counters, dry_run)
            parent = Path(found).parent
            if parent.name.lower() in {"nodejs", "npm"}:
                remove_path(str(parent), counters, dry_run)


def split_path_entries(raw: str) -> List[str]:
    return [entry for entry in raw.split(";") if entry.strip()]


def is_node_related_path(entry: str, include_nvm: bool) -> bool:
    normalized = os.path.normcase(os.path.normpath(entry.strip().strip('"')))
    normalized = normalized.replace("/", "\\")
    node_pattern = r"(^|\\)(nodejs|npm|npm-cache|node-gyp)(\\|$)"
    nvm_pattern = r"(^|\\)nvm(\\|$)"
    if re.search(node_pattern, normalized, flags=re.IGNORECASE):
        return True
    if include_nvm and re.search(nvm_pattern, normalized, flags=re.IGNORECASE):
        return True
    return False


def clean_path_value(raw: str, include_nvm: bool) -> Tuple[str, bool]:
    old_entries = split_path_entries(raw)
    new_entries = [e for e in old_entries if not is_node_related_path(e, include_nvm)]
    changed = old_entries != new_entries
    return ";".join(new_entries), changed


def update_registry_path(
    root: "winreg.HKEYType",
    subkey: str,
    counters: ResultCounters,
    dry_run: bool,
    include_nvm: bool,
) -> None:
    access = winreg.KEY_READ | winreg.KEY_SET_VALUE
    try:
        with winreg.OpenKey(root, subkey, 0, access) as key:
            try:
                raw_path, value_type = winreg.QueryValueEx(key, "Path")
            except OSError:
                print(f"[SKIP] PATH not set in {subkey}")
                counters.skipped += 1
                return
            if not isinstance(raw_path, str):
                print(f"[SKIP] PATH in {subkey} is not a string.")
                counters.skipped += 1
                return
            new_path, changed = clean_path_value(raw_path, include_nvm)
            if not changed:
                print(f"[SKIP] PATH already clean in {subkey}")
                counters.skipped += 1
                return
            print(f"[PATH] Updating {subkey}")
            if dry_run:
                counters.path_updates += 1
                return
            winreg.SetValueEx(key, "Path", 0, value_type, new_path)
            counters.path_updates += 1
    except PermissionError as exc:
        counters.failed += 1
        print(f"[FAIL] PATH update in {subkey}: {exc}")
    except OSError as exc:
        counters.failed += 1
        print(f"[FAIL] PATH update in {subkey}: {exc}")


def broadcast_env_change() -> None:
    HWND_BROADCAST = 0xFFFF
    WM_SETTINGCHANGE = 0x001A
    SMTO_ABORTIFHUNG = 0x0002
    try:
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST,
            WM_SETTINGCHANGE,
            0,
            "Environment",
            SMTO_ABORTIFHUNG,
            5000,
            None,
        )
    except Exception:
        pass


def kill_node_processes(dry_run: bool) -> None:
    for proc in ("node.exe", "npm.exe", "npx.exe", "node-gyp.exe"):
        run_command(["taskkill", "/F", "/IM", proc], dry_run=dry_run)


def uninstall_apps(counters: ResultCounters, dry_run: bool, include_nvm: bool) -> None:
    entries = list(iter_uninstall_entries(include_nvm))
    if not entries:
        print("[INFO] No uninstall entries found for Node.js.")
        return
    print(f"[INFO] Found {len(entries)} uninstall entries.")

    for entry in entries:
        label = entry["display_name"] or entry["subkey"]
        quiet_cmd = normalize_uninstall_command(entry.get("quiet_uninstall", ""))
        normal_cmd = normalize_uninstall_command(entry.get("uninstall", ""))
        command = quiet_cmd or normal_cmd
        if not command:
            print(f"[SKIP] No uninstall command for: {label}")
            counters.skipped += 1
            continue
        print(f"[UNINSTALL] {label}")
        counters.uninstall_attempts += 1
        rc, out, err = run_command([command], dry_run=dry_run, shell=True, timeout=600)
        if rc == 0:
            counters.uninstall_success += 1
            continue
        if quiet_cmd and normal_cmd and quiet_cmd != normal_cmd:
            print(f"[INFO] Quiet uninstall failed, retrying standard uninstall: {label}")
            rc2, out2, err2 = run_command([normal_cmd], dry_run=dry_run, shell=True, timeout=600)
            if rc2 == 0:
                counters.uninstall_success += 1
                continue
            err = f"{err}\n{err2}".strip()
            out = f"{out}\n{out2}".strip()
        counters.failed += 1
        print(f"[FAIL] Uninstall failed ({label}), rc={rc}")
        if out:
            print(f"       stdout: {out[:400]}")
        if err:
            print(f"       stderr: {err[:400]}")


def clean_current_process_path(include_nvm: bool) -> None:
    current = os.environ.get("PATH", "")
    new_value, changed = clean_path_value(current, include_nvm)
    if changed:
        os.environ["PATH"] = new_value


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Completely remove Node.js from Windows.")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without changing the system.")
    parser.add_argument(
        "--yes",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Skip confirmation prompt (default: enabled).",
    )
    parser.add_argument(
        "--include-nvm",
        action="store_true",
        help="Also remove nvm-windows leftovers if found.",
    )
    parser.add_argument(
        "--elevate",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Relaunch script with admin rights if not already elevated (default: enabled).",
    )
    return parser.parse_args()


def main() -> int:
    if not is_windows():
        print("This script is for Windows only.")
        return 2
    if winreg is None:
        print("winreg is unavailable. Please run this with Python on Windows.")
        return 2

    args = parse_args()

    if args.elevate and not is_admin():
        script_path = os.path.abspath(sys.argv[0])
        passthrough_args = [script_path] + [a for a in sys.argv[1:] if a != "--elevate"]
        print("[INFO] Relaunching with admin rights...")
        ok = elevate_self(passthrough_args)
        if not ok:
            print("[FAIL] Could not request elevation.")
            return 1
        return 0

    print("Node.js full removal (Windows)")
    print(f"- Admin: {'yes' if is_admin() else 'no'}")
    print(f"- Dry run: {'yes' if args.dry_run else 'no'}")
    print(f"- Include NVM: {'yes' if args.include_nvm else 'no'}")
    print("")

    if not args.yes and not args.dry_run:
        confirm = input("This will uninstall Node.js and delete related files/PATH entries. Continue? [y/N] ")
        if confirm.strip().lower() not in {"y", "yes"}:
            print("Cancelled.")
            return 0

    counters = ResultCounters()

    print("\n[1/7] npm cache clean --force")
    npm = shutil.which("npm")
    if npm:
        rc, out, err = run_command(["npm", "cache", "clean", "--force"], dry_run=args.dry_run)
        if rc != 0:
            print(f"[WARN] npm cache clean failed, rc={rc}")
            if out:
                print(f"       stdout: {out[:300]}")
            if err:
                print(f"       stderr: {err[:300]}")
    else:
        print("[SKIP] npm not found in PATH.")

    print("\n[2/7] Uninstall entries from registry")
    uninstall_apps(counters, args.dry_run, args.include_nvm)

    print("\n[3/7] Kill node-related processes")
    kill_node_processes(args.dry_run)

    print("\n[4/7] Remove known leftover files/folders")
    fixed_paths, glob_paths = collect_candidate_paths(args.include_nvm)
    for p in fixed_paths:
        remove_path(p, counters, args.dry_run)
    for pattern in glob_paths:
        remove_glob(pattern, counters, args.dry_run)

    print("\n[5/7] Clean PATH (user + machine)")
    update_registry_path(
        winreg.HKEY_CURRENT_USER,
        r"Environment",
        counters,
        args.dry_run,
        args.include_nvm,
    )
    update_registry_path(
        winreg.HKEY_LOCAL_MACHINE,
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        counters,
        args.dry_run,
        args.include_nvm,
    )
    clean_current_process_path(args.include_nvm)

    print("\n[6/7] where node/npm/npx cleanup")
    clean_with_where(counters, args.dry_run)

    print("\n[7/7] Broadcast environment change")
    if args.dry_run:
        print("[SKIP] Dry run; environment change broadcast not sent.")
    else:
        broadcast_env_change()
        print("[OK] Environment update broadcast sent.")

    print("\nSummary")
    print(f"- Removed (or would remove): {counters.removed}")
    print(f"- PATH updates: {counters.path_updates}")
    print(f"- Uninstall attempts: {counters.uninstall_attempts}")
    print(f"- Uninstall successes: {counters.uninstall_success}")
    print(f"- Skipped: {counters.skipped}")
    print(f"- Failed: {counters.failed}")
    print("")
    print("Recommended: reboot Windows after completion.")
    if not is_admin():
        print("Note: Not running as admin; machine-level PATH or protected folders may remain.")
    return 0 if counters.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
