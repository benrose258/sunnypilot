"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.common.hardware import PC
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.sunnypilot.system.external_storage import Action, Disk, ExternalStorage, State
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.multilang import tr, tr_noop
from openpilot.system.ui.sunnypilot.widgets.list_view import ButtonActionSP, ListItemSP
from openpilot.system.ui.widgets import DialogResult
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog, alert_dialog

DESCRIPTION = tr_noop("Plug a USB drive into the aux port to keep more driving footage. When internal storage is full, " +
                      "the oldest footage moves to the drive instead of being deleted.")

STATUS = {
  State.NO_DRIVE: tr_noop("insert drive"),
  State.UNREADABLE: tr_noop("can't read drive"),
  State.NEEDS_FORMAT: tr_noop("needs format"),
  State.NOT_MOUNTED: tr_noop("drive detected"),
}
NEXT_ACTION = {
  State.NO_DRIVE: Action.CHECK,
  State.UNREADABLE: Action.CHECK,
  State.NEEDS_FORMAT: Action.FORMAT,
  State.NOT_MOUNTED: Action.MOUNT,
  State.MOUNTED: Action.UNMOUNT,
}
BUTTON = {
  Action.CHECK: tr_noop("CHECK"),
  Action.MOUNT: tr_noop("MOUNT"),
  Action.UNMOUNT: tr_noop("UNMOUNT"),
  Action.FORMAT: tr_noop("FORMAT"),
}
PROGRESS = {
  Action.CHECK: tr_noop("checking"),
  Action.MOUNT: tr_noop("mounting"),
  Action.UNMOUNT: tr_noop("unmounting"),
  Action.FORMAT: tr_noop("formatting"),
}
ERROR = {
  Action.MOUNT: tr_noop("Couldn't mount the drive. Unplug it, plug it back in and try again."),
  Action.UNMOUNT: tr_noop("Couldn't unmount the drive. Footage may be moving to it right now, so try again in a minute."),
  Action.FORMAT: tr_noop("Couldn't format the drive. Unplug it, plug it back in and try again."),
}


class ExternalStorageItem(ListItemSP):
  def __init__(self, storage: ExternalStorage):
    self._storage = storage
    action_item = ButtonActionSP(self._button_text, enabled=lambda: not PC and ui_state.is_offroad() and storage.busy is None)
    action_item.set_value(self._status_text)
    super().__init__(lambda: tr("External Storage"), description=lambda: tr(DESCRIPTION), callback=self._on_click, action_item=action_item)

  def _button_text(self) -> str:
    return tr("LOADING") if self._storage.busy is not None else tr(BUTTON[NEXT_ACTION[self._storage.status.state]])

  def _status_text(self) -> str:
    busy, status = self._storage.busy, self._storage.status
    if busy is not None:
      return tr(PROGRESS[busy])
    if status.state == State.MOUNTED:
      return f"{status.used / 2**30:.0f}G/{status.size / 2**30:.0f}G"
    return tr(STATUS[status.state])

  def _update_state(self):
    super()._update_state()
    if self._storage.error is not None:
      gui_app.push_widget(alert_dialog(tr(ERROR[self._storage.error])))
      self._storage.error = None

  def _on_click(self):
    status = self._storage.status
    action = NEXT_ACTION[status.state]
    if action == Action.FORMAT and status.disk is not None:
      self._confirm_format(status.disk)
    else:
      self._storage.request(action)

  def _confirm_format(self, disk: Disk):
    def on_result(result: DialogResult):
      # the dialog stays open when the car starts
      if result == DialogResult.CONFIRM and ui_state.is_offroad():
        self._storage.request(Action.FORMAT, disk)

    text = tr("Format {} ({} GB)? This erases everything on the drive.").format(disk.model, round(disk.size / 1e9))
    gui_app.push_widget(ConfirmDialog(text, tr("Format"), callback=on_result))
