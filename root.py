#!/usr/bin/env python3
"""
Python PRoot VPS Manager

Creates isolated Linux userlands with PRoot. This is NOT a KVM virtual machine.
The RAM value is saved as a requested/display setting only; PRoot does not enforce
per-instance RAM limits. The hostname is passed to the guest shell via HOSTNAME.
A KVM choice is saved as a preference only; this PRoot manager does not activate KVM.

Requirements:
- Linux host
- Python 3.11.4 or newer
- x86_64 host for the bundled rootfs choices and PRoot binary
- No third-party Python packages
"""

import copy
import json
import os
import platform
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request
from decimal import Decimal, InvalidOperation
import shlex
from pathlib import Path

VERSION = "1.5.0"
HOME = Path(__file__).resolve().parent
BIN_DIR = HOME / "bin"
VPS_DIR = HOME / "instances"
DOWNLOAD_DIR = HOME / "downloads"
CONFIG_FILE = HOME / "config.json"
PROOT = BIN_DIR / "proot"

ARCH = platform.machine().lower()
PROOT_URL = "https://proot.gitlab.io/proot/bin/proot"

OS_LIST = {
    "1": {
        "name": "Ubuntu 24.04 LTS",
        "id": "ubuntu-24.04",
        "url": "https://cloud-images.ubuntu.com/releases/server/server/24.04/release/ubuntu-24.04-server-cloudimg-amd64-root.tar.xz",
        "compression": "xz",
    },
    "2": {
        "name": "Ubuntu 22.04 LTS",
        "id": "ubuntu-22.04",
        "url": "https://cloud-images.ubuntu.com/releases/releases/22.04/release/ubuntu-22.04-server-cloudimg-amd64-root.tar.xz",
        "compression": "xz",
    },
    "3": {
        "name": "Debian 12 Bookworm",
        "id": "debian-12",
        "url": "https://github.com/debuerreotype/docker-debian-artifacts/raw/dist-amd64/bookworm/rootfs.tar.xz",
        "compression": "xz",
    },
    "4": {
        "name": "Debian 13 Trixie",
        "id": "debian-13",
        "url": "https://github.com/debuerreotype/docker-debian-artifacts/raw/dist-amd64/trixie/rootfs.tar.xz",
        "compression": "xz",
    },
    "5": {
        "name": "Alpine Linux",
        "id": "alpine",
        "url": "https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/x86_64/alpine-minirootfs-latest-x86_64.tar.gz",
        "compression": "gz",
    },
}

DEFAULT_RESOLV = "nameserver 1.1.1.1\nnameserver 8.8.8.8\nnameserver 8.8.4.4\n"
DEFAULT_RAM_MB = 2048
DEFAULT_HOSTNAME = "cloud"
DEFAULT_CPU_NAME = "Python Panel"
DEFAULT_GPU_NAME = "Python Panel"


def banner():
    print(f"""
================================================
              PYTHON VPS MANAGER
================================================
              PRoot VPS Manager
              Version: {VERSION}
================================================
NOTE: This manager creates PRoot environments,
not real KVM virtual machines.
""")


def pause():
    input("\nPress ENTER to continue...")


def initialize():
    for directory in (BIN_DIR, VPS_DIR, DOWNLOAD_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    if not CONFIG_FILE.exists():
        save_config({"version": VERSION, "instances": {}})


def load_config():
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("config root must be an object")
        if not isinstance(data.get("instances"), dict):
            data["instances"] = {}
        data["version"] = VERSION
        return data
    except (OSError, json.JSONDecodeError, ValueError):
        return {"version": VERSION, "instances": {}}


def save_config(data):
    temp = CONFIG_FILE.with_suffix(".json.tmp")
    temp.write_text(json.dumps(data, indent=4), encoding="utf-8")
    temp.replace(CONFIG_FILE)


def get_host_memory_mb():
    """Return total physical host memory in MiB, or None when unavailable."""
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        page_count = os.sysconf("SC_PHYS_PAGES")
        return int(page_size * page_count // (1024 * 1024))
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def format_ram(ram_mb):
    if ram_mb >= 1024 and ram_mb % 1024 == 0:
        return f"{ram_mb // 1024} GB"
    if ram_mb >= 1024:
        return f"{ram_mb / 1024:.2f} GB"
    return f"{ram_mb} MB"


def parse_ram(value):
    """Parse a RAM request such as 8, 8GB, 512MB, or 1.5 GB into MiB."""
    text = value.strip().upper().replace(" ", "")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(B|KB|KIB|MB|MIB|GB|GIB|TB|TIB)?", text)
    if not match:
        raise ValueError("Enter RAM like 8, 8GB, 512MB, or 1.5GB.")

    try:
        amount = Decimal(match.group(1))
    except InvalidOperation as exc:
        raise ValueError("Invalid RAM value.") from exc

    unit = match.group(2) or "GB"  # A number without a unit means GB.
    multipliers = {
        "B": Decimal(1) / Decimal(1024 * 1024),
        "KB": Decimal(1) / Decimal(1024),
        "KIB": Decimal(1) / Decimal(1024),
        "MB": Decimal(1),
        "MIB": Decimal(1),
        "GB": Decimal(1024),
        "GIB": Decimal(1024),
        "TB": Decimal(1024 * 1024),
        "TIB": Decimal(1024 * 1024),
    }
    ram_mb = int(amount * multipliers[unit])
    if ram_mb < 128:
        raise ValueError("RAM request must be at least 128 MB.")
    return ram_mb


def ask_ram():
    while True:
        value = input("Enter RAM [default 2 GB]: ").strip()
        if not value:
            return DEFAULT_RAM_MB
        try:
            ram_mb = parse_ram(value)
            host_mb = get_host_memory_mb()
            if host_mb and ram_mb > host_mb:
                print(
                    f"Warning: {format_ram(ram_mb)} is more than the host's "
                    f"detected physical RAM ({format_ram(host_mb)})."
                )
            print(f"RAM setting saved: {format_ram(ram_mb)}")
            print("Note: PRoot cannot enforce this as a real RAM limit.")
            return ram_mb
        except ValueError as exc:
            print(f"Invalid RAM: {exc}")


def valid_hostname(hostname):
    if len(hostname) > 63:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", hostname))


def ask_hostname():
    while True:
        hostname = input(f"Enter hostname [default {DEFAULT_HOSTNAME}]: ").strip()
        if not hostname:
            return DEFAULT_HOSTNAME
        if valid_hostname(hostname):
            return hostname
        print("Invalid hostname. Use letters, numbers, and hyphens only; no spaces.")


def ask_kvm():
    while True:
        value = input("Enable KVM? (yes/no) [default no]: ").strip().lower()
        if value in ("", "n", "no"):
            return False
        if value in ("y", "yes"):
            if Path("/dev/kvm").exists():
                print("/dev/kvm detected on the host.")
            else:
                print("Warning: /dev/kvm was not found on this host.")
            print("This PRoot manager cannot activate KVM; this is saved as a preference only.")
            return True
        print("Please enter yes or no.")



def ask_display_name(label, default):
    while True:
        value = input(f"Enter {label} [default {default}]: ").strip()
        if not value:
            return default
        if len(value) > 100 or any(ord(ch) < 32 for ch in value):
            print("Please enter a display name up to 100 characters.")
            continue
        return value


def ask_auto_update():
    while True:
        value = input("[6] Automatically download updates, update guest packages, install Neofetch and start VPS? (yes/no) [default no]: ").strip().lower()
        if value in ("", "n", "no"):
            return False
        if value in ("y", "yes"):
            return True
        print("Please enter yes or no.")

def download(url, destination, retries=3):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".part")
    request_headers = {"User-Agent": f"Python-PRoot-VPS-Manager/{VERSION}"}
    last_error = None

    for attempt in range(1, retries + 1):
        try:
            print(f"\nDownloading (attempt {attempt}/{retries}):\n{url}")
            request = urllib.request.Request(url, headers=request_headers)
            with urllib.request.urlopen(request, timeout=60) as response:
                total = int(response.headers.get("Content-Length", "0"))
                received = 0
                with temporary.open("wb") as output:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)
                        received += len(chunk)
                        if total:
                            percent = received * 100 // total
                            print(
                                f"\rProgress: {percent:3d}% "
                                f"({received // (1024 * 1024)} MiB)",
                                end="",
                                flush=True,
                            )
                        else:
                            print(
                                f"\rDownloaded: {received // (1024 * 1024)} MiB",
                                end="",
                                flush=True,
                            )

            if not temporary.exists() or temporary.stat().st_size == 0:
                raise RuntimeError("Downloaded file is empty")
            temporary.replace(destination)
            print("\nDownload complete.")
            return True
        except Exception as exc:
            last_error = exc
            temporary.unlink(missing_ok=True)
            print(f"\nDownload attempt {attempt} failed: {exc}")
            if attempt < retries:
                time.sleep(2)

    print(f"\nDownload failed after {retries} attempts: {last_error}")
    return False


def install_proot():
    if PROOT.exists():
        try:
            PROOT.chmod(0o755)
            result = subprocess.run(
                [str(PROOT), "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                env={**os.environ, "PROOT_NO_SECCOMP": "1"},
            )
            if result.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        PROOT.unlink(missing_ok=True)

    if ARCH not in ("x86_64", "amd64"):
        print(f"Unsupported host architecture: {ARCH}")
        print("This script's PRoot download is for x86_64 Linux.")
        return False

    print("\nInstalling standalone PRoot binary...")
    if not download(PROOT_URL, PROOT):
        return False

    try:
        PROOT.chmod(0o755)
        result = subprocess.run(
            [str(PROOT), "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, "PROOT_NO_SECCOMP": "1"},
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(detail or "Binary verification failed")
        print("PRoot installed and verified.")
        return True
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        PROOT.unlink(missing_ok=True)
        print(f"PRoot verification failed: {exc}")
        return False


def safe_extract_rootfs(archive, destination, compression):
    """Extract a rootfs archive while blocking path traversal."""
    mode = "r:xz" if compression == "xz" else "r:gz"
    destination = Path(destination).resolve()

    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError(
            "Python 3.11.4+ is required for safe tar extraction. "
            "Use Python 3.12 or newer if possible."
        )

    def safe_filter(member, extraction_path):
        name = member.name
        if name.startswith("/"):
            raise tarfile.FilterError(f"Unsafe absolute archive path: {name}")

        normalized = posixpath.normpath(name)
        if normalized == ".." or normalized.startswith("../"):
            raise tarfile.FilterError(f"Path traversal in archive: {name}")

        if member.isdev() or member.isfifo():
            return None

        member = copy.copy(member)
        if member.issym() and member.linkname.startswith("/"):
            target = member.linkname.lstrip("/")
            parent = posixpath.dirname(member.name) or "."
            member.linkname = posixpath.relpath(target, parent)
        if member.islnk() and member.linkname.startswith("/"):
            member.linkname = member.linkname.lstrip("/")

        return tarfile.data_filter(member, str(destination))

    with tarfile.open(archive, mode) as tar:
        tar.extractall(path=destination, filter=safe_filter)


def valid_name(name):
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", name))


def write_resolv(destination):
    """Write a usable resolv.conf inside the guest, replacing any symlink."""
    resolv = destination / "etc" / "resolv.conf"
    resolv.parent.mkdir(parents=True, exist_ok=True)
    try:
        if resolv.is_symlink():
            resolv.unlink()
        elif resolv.exists():
            resolv.chmod(0o644)
        resolv.write_text(DEFAULT_RESOLV, encoding="utf-8")
    except OSError as exc:
        print(f"Warning: could not write guest resolv.conf: {exc}")


def create_vps(name, os_info, ram_mb, hostname, kvm_requested, cpu_name, gpu_name, auto_update):
    if not valid_name(name):
        print("Invalid name. Use letters, numbers, dot, dash or underscore.")
        return

    destination = VPS_DIR / name
    archive = DOWNLOAD_DIR / f"{name}.rootfs.tar"
    if destination.exists():
        print("A VPS with this name already exists.")
        return

    print(f"""
================================================
                 VPS INSTALLER
================================================
Name: {name}
OS: {os_info['name']}
Host architecture: {ARCH}
Requested RAM: {format_ram(ram_mb)}
Hostname: {hostname}
KVM requested: {'Yes' if kvm_requested else 'No'}
CPU display name: {cpu_name}
GPU display name: {gpu_name}
Auto update/start: {'Yes' if auto_update else 'No'}
================================================
""")
    print("Important: RAM is a saved setting, not an enforced limit.")
    print("Important: KVM is not activated by this PRoot-based manager.\n")

    if not download(os_info["url"], archive):
        return

    try:
        destination.mkdir(parents=True, exist_ok=False)
        print("\nExtracting Linux filesystem...")
        safe_extract_rootfs(archive, destination, os_info["compression"])

        for directory in ("root", "tmp", "dev", "proc", "sys", "run", "etc"):
            (destination / directory).mkdir(parents=True, exist_ok=True)

        try:
            (destination / "tmp").chmod(0o1777)
        except OSError:
            pass

        write_resolv(destination)

        metadata = {
            "name": name,
            "os": os_info["name"],
            "os_id": os_info["id"],
            "architecture": ARCH,
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "created_by": f"Python PRoot VPS Manager {VERSION}",
            "runtime": "PRoot",
            "ram_mb": ram_mb,
            "hostname": hostname,
            "kvm_requested": bool(kvm_requested),
            "ram_limit_enforced": False,
            "kvm_active": False,
            "cpu_display_name": cpu_name,
            "gpu_display_name": gpu_name,
            "auto_update_requested": bool(auto_update),
            "neofetch_configured": False,
        }
        (destination / ".vps-info.json").write_text(
            json.dumps(metadata, indent=4), encoding="utf-8"
        )

        config = load_config()
        config["instances"][name] = metadata
        config["version"] = VERSION
        save_config(config)

        print(f"""
================================================
             VPS INSTALLED SUCCESSFULLY
================================================
VPS name: {name}
Operating system: {os_info['name']}
Requested RAM: {format_ram(ram_mb)}
Hostname: {hostname}
KVM requested: {'Yes' if kvm_requested else 'No'}
Directory: {destination}
================================================
""")
        if auto_update:
            if update_guest_and_install_neofetch(destination, os_info, metadata):
                metadata["neofetch_configured"] = True
                (destination / ".vps-info.json").write_text(
                    json.dumps(metadata, indent=4), encoding="utf-8"
                )
                config = load_config()
                config["instances"][name] = metadata
                save_config(config)
            print("\nStarting VPS automatically...\n")
            enter_vps(name)
    except Exception as exc:
        print(f"\nInstallation failed: {exc}")
        shutil.rmtree(destination, ignore_errors=True)
    finally:
        archive.unlink(missing_ok=True)



def run_guest_command(destination, command, timeout=1800):
    """Run a command inside a PRoot guest without modifying the host OS."""
    shell = "/bin/bash" if (destination / "bin/bash").exists() else "/bin/sh"
    args = [
        str(PROOT), "-0", "-r", str(destination),
        "-b", "/dev", "-b", "/proc", "-b", "/sys",
        "-b", "/etc/resolv.conf:/etc/resolv.conf",
        "-w", "/root", shell, "-lc", command,
    ]
    env = os.environ.copy()
    env.update({"HOME": "/root", "USER": "root", "LOGNAME": "root",
                "HOSTNAME": "cloud", "TERM": env.get("TERM", "xterm-256color"),
                "PROOT_NO_SECCOMP": "1"})
    return subprocess.run(args, env=env, check=False, timeout=timeout)


def configure_neofetch(destination, cpu_name, gpu_name):
    """Install a Neofetch config with extra custom CPU/GPU display labels."""
    config_dir = destination / "root" / ".config" / "neofetch"
    config_dir.mkdir(parents=True, exist_ok=True)
    cpu = shlex.quote(cpu_name)
    gpu = shlex.quote(gpu_name)
    lines = [
        "# Generated by Python PRoot VPS Manager.",
        "# CPU Name and GPU Name are custom labels, not hardware overrides.",
        "print_info() {",
        "    info title",
        "    info underline",
        '    info "OS" distro',
        '    info "Host" model',
        '    info "Kernel" kernel',
        '    info "Uptime" uptime',
        '    info "Packages" packages',
        '    info "Shell" shell',
        '    info "Terminal" term',
        '    info "CPU" cpu',
        '    info "GPU" gpu',
        f'    info "CPU Name" {cpu}',
        f'    info "GPU Name" {gpu}',
        '    info "Memory" memory',
        "}",
        "",
    ]
    (config_dir / "config.conf").write_text("\n".join(lines), encoding="utf-8")


def update_guest_and_install_neofetch(destination, os_info, metadata):
    """Update packages inside the guest and install Neofetch, never the host."""
    if not install_proot():
        print("Could not prepare PRoot, so automatic guest updates were skipped.")
        return False
    os_id = metadata.get("os_id", "")
    if os_id.startswith(("ubuntu", "debian")):
        command = "export DEBIAN_FRONTEND=noninteractive; apt-get update && apt-get -y upgrade && apt-get install -y neofetch"
    elif os_id == "alpine":
        command = "apk update && apk upgrade && apk add neofetch"
    else:
        print("Automatic package update is not configured for this OS.")
        return False

    print("\nUpdating packages inside the VPS and installing Neofetch...")
    try:
        result = run_guest_command(destination, command)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Guest update failed: {exc}")
        return False
    if result.returncode != 0:
        print("Guest update or Neofetch installation failed. You can enter the VPS later and retry manually.")
        return False

    configure_neofetch(
        destination,
        metadata.get("cpu_display_name", DEFAULT_CPU_NAME),
        metadata.get("gpu_display_name", DEFAULT_GPU_NAME),
    )
    print("Neofetch installed and configured. Run 'neofetch' inside the VPS.")
    return True

def select_os():
    print("""
================================================
                SELECT LINUX OS
================================================
""")
    for key, item in OS_LIST.items():
        print(f" [{key}] {item['name']}")
    print(" [0] Back")
    print("================================================")

    choice = input("Select OS: ").strip()
    if choice == "0":
        return
    os_info = OS_LIST.get(choice)
    if not os_info:
        print("Invalid OS selection.")
        return

    name = input("Enter VPS name (example: ubuntu1): ").strip()
    if not valid_name(name):
        print("Invalid VPS name. Example: ubuntu1")
        return

    # These are requested configuration fields for each new PRoot instance.
    ram_mb = ask_ram()
    hostname = ask_hostname()
    kvm_requested = ask_kvm()
    cpu_name = ask_display_name("CPU display name", DEFAULT_CPU_NAME)
    gpu_name = ask_display_name("GPU display name", DEFAULT_GPU_NAME)
    auto_update = ask_auto_update()
    create_vps(name, os_info, ram_mb, hostname, kvm_requested,
               cpu_name, gpu_name, auto_update)


def enter_vps(name):
    if not valid_name(name):
        print("Invalid VPS name.")
        return

    destination = VPS_DIR / name
    if not destination.is_dir():
        print("VPS not found.")
        return

    if not install_proot():
        return

    shell = "/bin/bash" if (destination / "bin/bash").exists() else "/bin/sh"
    if not (destination / shell.lstrip("/")).exists():
        print("No supported shell found in this root filesystem.")
        return

    write_resolv(destination)

    metadata = {}
    info_file = destination / ".vps-info.json"
    try:
        metadata = json.loads(info_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass

    hostname = metadata.get("hostname", DEFAULT_HOSTNAME)
    ram_mb = metadata.get("ram_mb", DEFAULT_RAM_MB)
    cpu_name = metadata.get("cpu_display_name", DEFAULT_CPU_NAME)
    gpu_name = metadata.get("gpu_display_name", DEFAULT_GPU_NAME)
    command = [
        str(PROOT),
        "-0",
        "-r", str(destination),
        "-b", "/dev",
        "-b", "/proc",
        "-b", "/sys",
        "-b", "/etc/resolv.conf:/etc/resolv.conf",
        "-w", "/root",
        shell,
    ]

    env = os.environ.copy()
    env["HOME"] = "/root"
    env["USER"] = "root"
    env["LOGNAME"] = "root"
    env["SHELL"] = shell
    env["HOSTNAME"] = hostname
    env["VPS_HOSTNAME"] = hostname
    env["VPS_REQUESTED_RAM_MB"] = str(ram_mb)
    env["VPS_CPU_NAME"] = cpu_name
    env["VPS_GPU_NAME"] = gpu_name
    env["TERM"] = env.get("TERM", "xterm-256color")
    env["PROOT_NO_SECCOMP"] = "1"

    print(f"\nEntering {name}.")
    print(f"Configured hostname: {hostname}")
    print(f"Requested RAM setting: {format_ram(ram_mb)} (not enforced by PRoot)")
    print("Type 'exit' to return to the manager.\n")
    try:
        subprocess.run(command, env=env, check=False)
    except KeyboardInterrupt:
        print("\nVPS session interrupted.")
    except OSError as exc:
        print(f"Could not start VPS shell: {exc}")


def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for filename in files:
            file_path = os.path.join(root, filename)
            try:
                total += os.path.getsize(file_path)
            except OSError:
                pass
    return total


def list_vps():
    config = load_config()
    instances = config.get("instances", {})

    print("""
================================================
                  VPS INSTANCES
================================================
""")
    if not instances:
        print("No VPS installed.")
        return

    for name, info in instances.items():
        path = VPS_DIR / name
        state = "Installed" if path.is_dir() else "Missing files"
        print(f"Name: {name}")
        print(f"OS: {info.get('os', 'Unknown')}")
        print(f"Created: {info.get('created', 'Unknown')}")
        print(f"State: {state}")
        ram_mb = info.get("ram_mb")
        if isinstance(ram_mb, int) and ram_mb > 0:
            print(f"Requested RAM: {format_ram(ram_mb)} (not enforced)")
        print(f"Hostname: {info.get('hostname', DEFAULT_HOSTNAME)}")
        print(f"KVM requested: {'Yes' if info.get('kvm_requested', False) else 'No'}")
        print(f"CPU display name: {info.get('cpu_display_name', DEFAULT_CPU_NAME)}")
        print(f"GPU display name: {info.get('gpu_display_name', DEFAULT_GPU_NAME)}")
        print("Runtime: PRoot, not KVM")
        if path.is_dir():
            size_mb = dir_size(path) // (1024 * 1024)
            print(f"Disk usage: {size_mb} MiB")
        print("----------------------------------------")

    print(f"Total registered VPS: {len(instances)}")


def delete_vps():
    name = input("Enter VPS name: ").strip()
    if not valid_name(name):
        print("Invalid VPS name.")
        return

    destination = VPS_DIR / name
    config = load_config()
    registered = name in config.get("instances", {})
    if not destination.is_dir() and not registered:
        print("VPS not found.")
        return

    confirm = input(f"Delete VPS '{name}' and all its data? (yes/no): ")
    if confirm.strip().lower() != "yes":
        print("Deletion cancelled.")
        return

    if destination.is_dir():
        shutil.rmtree(destination, ignore_errors=True)
    config.get("instances", {}).pop(name, None)
    save_config(config)
    print(f"VPS '{name}' deleted.")


def main():
    if platform.system() != "Linux":
        print("This manager requires a Linux host.")
        return

    if sys.version_info < (3, 11, 4):
        print("Python 3.11.4 or newer is required.")
        return

    try:
        initialize()
    except OSError as exc:
        print(f"Cannot create manager directories beside root.py: {exc}")
        print("Choose a directory where your account has write permission.")
        return

    banner()
    while True:
        print("""
 [1] Install New VPS
 [2] Enter VPS
 [3] List VPS
 [4] Delete VPS
 [5] Exit
================================================
""")
        choice = input("Select: ").strip()
        if choice == "1":
            select_os()
        elif choice == "2":
            enter_vps(input("VPS name: ").strip())
        elif choice == "3":
            list_vps()
            pause()
        elif choice == "4":
            delete_vps()
            pause()
        elif choice == "5":
            print("Goodbye.")
            break
        else:
            print("Invalid selection.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nExiting...")
