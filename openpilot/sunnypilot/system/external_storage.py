"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import math
import os
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path

from openpilot.common.hardware import PC
from openpilot.common.hardware.hw import Paths
from openpilot.common.hardware.usb import read, read_int
from openpilot.common.realtime import drop_realtime
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.selfdrived.alertmanager import set_offroad_alert
from openpilot.system.loggerd.deleter import MIN_BYTES, MIN_PERCENT

DEV = Path("/dev")
SYS_BLOCK = Path("/sys/block")
PROC_MOUNTS = Path("/proc/mounts")
MOUNT_POINT = Path(Paths.log_root_external())

LABEL = b"openpilot"  # marks the drives we may use, also the ones that earlier versions formatted
EXT4_MAGIC = 0xEF53

# the deleter starts deleting footage from the drive at MIN_BYTES and MIN_PERCENT, so warn before that
NEARLY_FULL_BYTES = 2 * MIN_BYTES
NEARLY_FULL_PERCENT = MIN_PERCENT + 5


class State(Enum):
  NO_DRIVE = auto()
  UNREADABLE = auto()
  NEEDS_FORMAT = auto()
  NOT_MOUNTED = auto()
  MOUNTED = auto()


class Action(Enum):
  CHECK = auto()
  MOUNT = auto()
  UNMOUNT = auto()
  FORMAT = auto()


@dataclass(frozen=True)
class Disk:
  name: str
  devnum: int  # on the USB bus, a new one every time it's plugged in
  partitions: tuple[str, ...]
  size: int  # bytes
  model: str


@dataclass(frozen=True)
class Status:
  state: State = State.NO_DRIVE
  disk: Disk | None = None
  volume: str = ""  # the disk or partition to mount
  # bytes, while mounted
  size: int = 0
  used: int = 0
  free: int = 0

  @property
  def nearly_full(self) -> bool:
    return self.state == State.MOUNTED and (self.free < NEARLY_FULL_BYTES or 100 * self.free < NEARLY_FULL_PERCENT * self.size)


def sudo(*command: str, timeout: int = 30) -> bytes:
  # subprocess's own timeout can't stop a process of root's
  p = subprocess.run(["sudo", "-n", "timeout", "-k", "5", str(timeout), *command], stdin=subprocess.DEVNULL, capture_output=True)
  if p.returncode != 0:
    raise OSError(f"{' '.join(command)} exited with {p.returncode}: {p.stderr.decode(errors='replace').strip()}")
  return p.stdout


def mounts() -> dict[str, str]:
  """What's mounted, as mount point: device"""
  return {target: source for source, target, *_ in map(str.split, PROC_MOUNTS.read_text().splitlines())}


def usb_disks() -> list[Disk]:
  """The USB drives that aren't in use yet"""
  in_use = set(mounts().values())
  disks = []
  for path in sorted(p.resolve() for p in SYS_BLOCK.glob("sd*")):
    # internal storage is sd* too, but only USB devices have a devnum
    usb_device = next((p for p in path.parents if (p / "devnum").exists()), None)
    size = read_int(path / "size") * 512
    if usb_device is None or size == 0:  # no size means there's no card in the reader
      continue

    model = f"{read(path / 'device/vendor') or ''} {read(path / 'device/model') or ''}".strip()
    partitions = tuple(sorted(p.parent.name for p in path.glob("*/partition")))
    if in_use.isdisjoint(str(DEV / name) for name in (path.name, *partitions)):
      disks.append(Disk(path.name, read_int(usb_device / "devnum"), partitions, size, model or "USB drive"))
  return disks


def is_ours(volume: str) -> bool:
  """Whether it's ext4 with our label. Raises if it can't be read, so that's never mistaken for a drive that needs formatting."""
  # there's no udev to ask, and only root can read a drive that was plugged in after boot
  superblock = sudo("dd", f"if={DEV / volume}", "bs=1024", "skip=1", "count=1", "status=none")
  if len(superblock) < 1024:
    return False
  magic, label = struct.unpack_from("<H62x16s", superblock, 0x38)
  return magic == EXT4_MAGIC and label.rstrip(b"\0") == LABEL


def find_drive(disks: list[Disk]) -> Status:
  status = Status()
  for disk in disks:
    try:
      volume = next((v for v in (disk.name, *disk.partitions) if is_ours(v)), None)
    except OSError:
      cloudlog.exception(f"can't read {disk}")
      if status.state == State.NO_DRIVE:
        status = Status(State.UNREADABLE, disk)
      continue
    if volume is not None:
      return Status(State.NOT_MOUNTED, disk, volume)
    if status.state != State.NEEDS_FORMAT:
      status = Status(State.NEEDS_FORMAT, disk)
  return status


def mount(volume: str) -> None:
  if not MOUNT_POINT.is_dir():
    # the OS doesn't have it, and its partition is read-only and replaced by updates. so put a tmpfs over the empty /mnt
    sudo("mount", "-t", "tmpfs", "-o", "size=64k,mode=755", "tmpfs", str(MOUNT_POINT.parent))
    sudo("mkdir", str(MOUNT_POINT))
  sudo("mount", "-t", "ext4", "-o", "rw,noatime,nosuid,nodev,noexec", str(DEV / volume), str(MOUNT_POINT))
  # a new file system belongs to root, but the deleter has to write to it, and athena to list it including lost+found
  sudo("find", str(MOUNT_POINT), "-maxdepth", "1", "-user", "root", "-exec", "chown", f"{os.getuid()}:{os.getgid()}", "{}", "+")


def format_disk(disk: Disk) -> None:
  # it could have been swapped for another one since the user confirmed
  if disk not in usb_disks():
    raise FileNotFoundError(f"{disk} is gone")
  device = str(DEV / disk.name)
  sudo("wipefs", "-a", device)
  # straight on the disk, nothing needs a partition table. and without the 5% that's reserved for root by default
  sudo("mkfs.ext4", "-F", "-q", "-m", "0", "-L", LABEL.decode(), device, timeout=600)


class ExternalStorage:
  """Looks after a USB drive for driving footage, and raises an offroad alert when it needs the user. Runs in the UI process.

  While the drive is mounted, the deleter moves the oldest footage to it instead of deleting it."""
  CHECK_INTERVAL = 5.  # seconds
  STARTUP_TIME = 30.  # seconds until a drive that's plugged in at boot has shown up

  def __init__(self):
    self.status = Status()
    self.error: Action | None = None  # what the user asked for and failed. the UI clears it

    self._request: tuple[Action, Disk | None] | None = None
    self._running: Action | None = None
    self._wake = threading.Event()
    self._thread: threading.Thread | None = None

    self._found: tuple[list[Disk], Status] | None = None  # so that a drive is only read when it's new
    self._auto_mount_until = 0.  # after that, a drive that shows up waits for the user
    self._unmounted_disk: Disk | None = None  # the user knows, so it needs no alert
    self._alerts: dict[str, tuple[bool, str | None]] = {}

  @property
  def busy(self) -> Action | None:
    """What it's working on"""
    request = self._request
    return request[0] if request is not None else self._running

  def start(self) -> None:
    if PC or self._thread is not None:
      return
    self._auto_mount_until = time.monotonic() + self.STARTUP_TIME
    self._thread = threading.Thread(target=self._worker, daemon=True)
    self._thread.start()

  def request(self, action: Action, disk: Disk | None = None) -> None:
    self._request = (action, disk)
    self._wake.set()

  def _worker(self) -> None:
    drop_realtime()
    while True:
      try:
        self.update()
      except Exception:
        cloudlog.exception("external storage update failed")
      self._wake.wait(self.CHECK_INTERVAL)
      self._wake.clear()

  def update(self) -> None:
    request = self._request
    try:
      if request is not None:
        self._running, self._request, self._found = request[0], None, None
        self._handle(*request)

      self.status = self._check()
      if self.status.state == State.NOT_MOUNTED and time.monotonic() < self._auto_mount_until:
        self._running = Action.MOUNT
        self._mount(self.status.volume, by_user=request is not None)
        self.status = self._check()

      if self.status.state == State.MOUNTED:
        self._auto_mount_until = math.inf  # until the user unmounts it, so also if it drops out for a moment
      elif request is not None and request[0] == Action.UNMOUNT:
        self._unmounted_disk = self.status.disk
      self._update_alerts()
    finally:
      self._running = None

  def _handle(self, action: Action, disk: Disk | None) -> None:
    try:
      if action == Action.UNMOUNT:
        sudo("umount", str(MOUNT_POINT))
        self._auto_mount_until = 0.
      elif action == Action.FORMAT and disk is not None:
        format_disk(disk)
      if action in (Action.MOUNT, Action.FORMAT):
        self._auto_mount_until = math.inf
    except OSError:
      cloudlog.exception(f"external storage: {action} failed")
      self.error = action

  def _mount(self, volume: str, by_user: bool) -> None:
    try:
      mount(volume)
    except OSError:
      cloudlog.exception(f"failed to mount {volume}")
      self._auto_mount_until = 0.
      if by_user:
        self.error = Action.MOUNT

  def _check(self) -> Status:
    device = mounts().get(str(MOUNT_POINT))
    if device is not None and device.startswith(f"{DEV}/") and not Path(device).exists():
      # it was pulled out, and until this is gone the deleter keeps trying to move footage there
      sudo("umount", "-l", str(MOUNT_POINT))
      device = None
    if device is not None:
      stats = os.statvfs(MOUNT_POINT)
      return Status(State.MOUNTED, size=stats.f_blocks * stats.f_frsize, used=(stats.f_blocks - stats.f_bfree) * stats.f_frsize,
                    free=stats.f_bavail * stats.f_frsize)

    disks = usb_disks()
    if self._found is None or self._found[0] != disks:
      self._found = (disks, find_drive(disks))
    return self._found[1]

  def _update_alerts(self) -> None:
    status = self.status
    free = f"{status.free / 2**30:.0f} GB" if status.nearly_full else None
    for alert, show, extra_text in (
      ("Offroad_ExternalStorageFormat", status.state == State.NEEDS_FORMAT, None),
      ("Offroad_ExternalStorageMount", status.state == State.NOT_MOUNTED and status.disk != self._unmounted_disk, None),
      ("Offroad_ExternalStorageFull", status.nearly_full, free),
    ):
      if self._alerts.get(alert) != (show, extra_text):
        set_offroad_alert(alert, show, extra_text)
        self._alerts[alert] = (show, extra_text)
