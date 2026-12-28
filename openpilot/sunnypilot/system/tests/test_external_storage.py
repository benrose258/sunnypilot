"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import shutil
import struct
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openpilot.common.parameterized import parameterized
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.system import external_storage
from openpilot.sunnypilot.system.external_storage import Action, ExternalStorage, State, Status, usb_disks
from openpilot.system.loggerd.deleter import MIN_BYTES, MIN_PERCENT

GB = 1024 ** 3
UFS = "1d84000.ufshc"
USB, USB_2 = (f"a600000.ssusb/xhci-hcd.0.auto/usb1/1-{port}" for port in (1, 2))


class FakeDevice:
  """The parts of a device that this deals with, including root's tools. Fails on any other command."""
  def __init__(self, root: Path):
    self.root = root
    self.volumes: dict[str, bytes | None] = {}  # label of the ext4 file system on it, None for anything else
    self.unreadable: set[str] = set()
    self.busy = False
    self.free = 100 * GB
    self.devnum = 0
    self.wiped: list[str] = []
    for d in ("dev", "sys/block", "mnt"):
      (root / d).mkdir(parents=True)
    self.set_mounts([])
    self.plug("sda", UFS, {"sda1": b"system"})

  def patch(self):
    return mock.patch.multiple(external_storage, DEV=self.root / "dev", SYS_BLOCK=self.root / "sys/block", PROC_MOUNTS=self.root / "mounts",
                               MOUNT_POINT=self.root / "mnt/external_realdata", sudo=self.sudo,
                               os=mock.Mock(wraps=external_storage.os, statvfs=self.statvfs))

  def statvfs(self, _):
    return SimpleNamespace(f_frsize=1, f_blocks=120 * GB, f_bfree=self.free, f_bavail=self.free)

  @property
  def mounts(self) -> list[list[str]]:
    return [line.split() for line in (self.root / "mounts").read_text().splitlines()]

  def set_mounts(self, mounts):
    (self.root / "mounts").write_text("".join(f"{source} {target} ext4 rw 0 0\n" for source, target, *_ in mounts))

  @property
  def mounted(self) -> str | None:
    return next((Path(source).name for source, target, *_ in self.mounts if target.endswith("external_realdata")), None)

  def plug(self, name: str, bus: str = USB, partitions: dict[str, bytes | None] | None = None, label: bytes | None = None, model: str = "Ultra"):
    self.devnum += 1
    self.volumes |= {name: label} | (partitions or {})
    port = self.root / "sys/devices" / bus
    disk = port / "host6/6:0:0:0/block" / name
    for volume in partitions or {}:
      (disk / volume).mkdir(parents=True)
      (disk / volume / "partition").write_text("1\n")
    disk.mkdir(parents=True, exist_ok=True)
    if "/usb" in bus:
      (port / "devnum").write_text(f"{self.devnum}\n")
    (disk / "size").write_text("250000000\n")
    (disk / "device").mkdir()
    (disk / "device/vendor").write_text("SanDisk \n")
    (disk / "device/model").write_text(f"{model}  \n")
    (self.root / "sys/block" / name).symlink_to(disk)
    for volume in (name, *(partitions or {})):
      (self.root / "dev" / volume).touch()

  def unplug(self, name: str):
    link = self.root / "sys/block" / name
    shutil.rmtree(link.resolve())
    link.unlink()
    for node in (self.root / "dev").glob(f"{name}*"):
      node.unlink()

  def sudo(self, *command: str, timeout: int = 30) -> bytes:
    mount_point = self.root / "mnt/external_realdata"
    match command:
      case ("dd", volume, "bs=1024", "skip=1", "count=1", "status=none"):
        name = Path(volume).name
        if name in self.unreadable:
          raise OSError("Input/output error")
        label = self.volumes[name]
        return bytes(1024) if label is None else struct.pack("<56xH62x16s888x", 0xEF53, label)
      case ("mount", "-t", "tmpfs", "-o", _, "tmpfs", target) if target == str(mount_point.parent):
        self.set_mounts([*self.mounts, ("tmpfs", target)])
      case ("mkdir", target) if target == str(mount_point) and ["tmpfs", str(mount_point.parent)] == self.mounts[-1][:2]:
        mount_point.mkdir()
      case ("mount", "-t", "ext4", "-o", _, device, target) if target == str(mount_point) and mount_point.is_dir():
        if self.busy or self.volumes[Path(device).name] is None:
          raise OSError("wrong fs type")
        self.set_mounts([*self.mounts, (device, target)])
      case ("find", target, *_) if target == str(mount_point):
        pass
      case ("umount", *flags, target) if target == str(mount_point):
        if self.busy and "-l" not in flags:
          raise OSError("target is busy")
        self.set_mounts([m for m in self.mounts if m[1] != target])
      case ("wipefs", "-a", device):
        name = Path(device).name
        assert not any(Path(source).name.startswith(name) for source, *_ in self.mounts)
        self.wiped.append(name)
        for partition in (self.root / "sys/block" / name).resolve().glob(f"{name}*"):
          shutil.rmtree(partition)
          (self.root / "dev" / partition.name).unlink()
        self.volumes[name] = None
      case ("mkfs.ext4", "-F", "-q", "-m", "0", "-L", label, device):
        self.volumes[Path(device).name] = label.encode()
      case _:
        raise AssertionError(f"unexpected command: {command}")
    return b""


class TestExternalStorage(OpenpilotTestCase):
  def setup_method(self):
    self.device = FakeDevice(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
    self.enterContext(self.device.patch())
    self.storage = ExternalStorage()

  def boot(self):
    self.storage._auto_mount_until = time.monotonic() + self.storage.STARTUP_TIME
    self.storage.update()

  def do(self, action: Action, disk=None):
    self.storage.request(action, disk)
    assert self.storage.busy == action
    self.storage.update()
    assert self.storage.busy is None

  def assert_state(self, state: State, alert: str | None = None):
    assert self.storage.status.state == state
    active = {a for a in ("Format", "Mount", "Full") if Params().get(f"Offroad_ExternalStorage{a}") is not None}
    assert active == ({alert} if alert else set())

  def test_internal_storage_is_never_used(self):
    self.device.plug("sdb", UFS, {"sdb1": b"openpilot"})
    self.boot()
    assert usb_disks() == []
    self.assert_state(State.NO_DRIVE)

  @parameterized.expand([
    ({}, State.NEEDS_FORMAT, "Format"),
    ({"partitions": {"sdg1": None}}, State.NEEDS_FORMAT, "Format"),
    ({"partitions": {"sdg1": b"photos"}}, State.NEEDS_FORMAT, "Format"),  # somebody's ext4 drive
    ({"partitions": {"sdg1": b"openpilot"}}, State.NOT_MOUNTED, "Mount"),  # how earlier versions formatted it
    ({"label": b"openpilot"}, State.NOT_MOUNTED, "Mount"),
  ])
  def test_plugged_in_after_boot(self, drive, state, alert):
    self.storage.update()
    self.device.plug("sdg", **drive)
    self.storage.update()
    self.assert_state(state, alert)

  def test_unreadable_drive_is_not_offered_for_formatting(self):
    self.device.unreadable.add("sdg1")
    self.device.plug("sdg", partitions={"sdg1": b"openpilot"})
    self.storage.update()
    self.assert_state(State.UNREADABLE)

    self.device.unreadable.clear()
    self.do(Action.CHECK)
    self.assert_state(State.NOT_MOUNTED, "Mount")

  def test_drive_in_use_elsewhere_is_left_alone(self):
    self.device.plug("sdg", partitions={"sdg1": None})
    self.device.set_mounts([(self.device.root / "dev/sdg1", "/home/comma/usb")])
    self.boot()
    self.assert_state(State.NO_DRIVE)

  def test_mounts_at_boot(self):
    self.device.plug("sdg", partitions={"sdg1": b"openpilot"})
    self.boot()
    assert self.device.mounted == "sdg1"
    self.assert_state(State.MOUNTED)

  def test_mounts_again_after_dropping_out(self):
    self.device.plug("sdg", label=b"openpilot")
    self.boot()
    self.device.unplug("sdg")
    self.storage.update()
    assert self.device.mounted is None
    self.assert_state(State.NO_DRIVE)

    self.device.plug("sdh", label=b"openpilot")
    self.storage.update()
    assert self.device.mounted == "sdh"

  def test_unmount(self):
    self.device.plug("sdg", label=b"openpilot")
    self.boot()

    self.device.busy = True
    self.do(Action.UNMOUNT)
    assert self.storage.error == Action.UNMOUNT
    self.assert_state(State.MOUNTED)

    self.device.busy = False
    self.do(Action.UNMOUNT)
    self.storage.update()
    self.assert_state(State.NOT_MOUNTED)  # on purpose, so there's nothing to warn about

    self.device.unplug("sdg")
    self.storage.update()
    self.device.plug("sdg", label=b"openpilot")
    self.storage.update()
    self.assert_state(State.NOT_MOUNTED, "Mount")

  def test_failed_mount(self):
    self.device.plug("sdg", label=b"openpilot")
    self.device.busy = True
    self.boot()
    self.do(Action.MOUNT)
    assert self.storage.error == Action.MOUNT

    self.storage.error = None
    self.boot()
    assert self.storage.error is None  # nobody asked for it

    self.device.busy = False
    self.storage.update()
    self.assert_state(State.NOT_MOUNTED, "Mount")  # it's up to the user now
    self.do(Action.MOUNT)
    self.assert_state(State.MOUNTED)

  def test_format_only_touches_the_confirmed_drive(self):
    self.device.plug("sdg", partitions={"sdg1": None})
    self.device.plug("sdh", USB_2, partitions={"sdh1": None})
    self.storage.update()
    assert len(usb_disks()) == 2
    for disk in usb_disks():
      self.device.wiped.clear()
      self.do(Action.FORMAT, disk)
      assert self.device.wiped == [disk.name]
    self.assert_state(State.MOUNTED)

  def test_format_refuses_a_swapped_drive(self):
    self.device.plug("sdg")
    self.storage.update()
    confirmed = self.storage.status.disk
    self.device.unplug("sdg")
    self.device.plug("sdg")  # same port, name, model and size
    self.do(Action.FORMAT, confirmed)
    assert self.device.wiped == []
    assert self.storage.error == Action.FORMAT
    self.assert_state(State.NEEDS_FORMAT, "Format")

  def test_nearly_full(self):
    self.device.plug("sdg", label=b"openpilot")
    self.boot()
    self.assert_state(State.MOUNTED)
    self.device.free = 17 * GB
    self.storage.update()
    self.assert_state(State.MOUNTED, "Full")
    assert Params().get("Offroad_ExternalStorageFull")["extra"] == "17 GB"

  @parameterized.expand([32, 128, 1000, 4000])
  def test_warns_before_footage_is_deleted(self, size_gb):
    size = size_gb * GB
    deletes_at = max(MIN_BYTES, size * MIN_PERCENT // 100)
    assert Status(State.MOUNTED, size=size, free=deletes_at + 2 * GB).nearly_full
    assert not Status(State.MOUNTED, size=size, free=size // 2).nearly_full
