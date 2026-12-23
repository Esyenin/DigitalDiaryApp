"""Mobile exchange stays opt-in and uses a separate database session."""
from copy import copy
from hashlib import sha256
from pathlib import Path

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import (QComboBox, QDialog, QFileDialog, QLabel, QPushButton, QVBoxLayout)
from sqlalchemy.exc import SQLAlchemyError

from app.ui.data.mobile import Assignment, MobileExchange


class MobileDialog(QDialog):
    def __init__(self, parent, lesson_id):
        super().__init__(parent)
        self.setWindowTitle("Mobile roll call")
        self.setMinimumWidth(440)
        self.lesson_id = lesson_id
        self.repo = copy(parent.repository)
        self.repo.session = self.repo.session_factory()
        self.finished.connect(lambda _: self.repo.close())
        self.exchange = None
        self.settings = QSettings("DigitalDiary", "Mobile")
        # Never reuse a directory just because two servers have equally named databases.
        url = self.repo.engine.url.render_as_string(hide_password=True)
        self.key = "directory/" + sha256(url.encode()).hexdigest()
        layout = QVBoxLayout(self)
        self.directory = QPushButton("Choose exchange directory")
        self.directory.clicked.connect(self.choose)
        layout.addWidget(self.directory)
        self.owner = QLabel()
        layout.addWidget(self.owner)
        self.devices = QComboBox()
        layout.addWidget(self.devices)
        self.assign = QPushButton("Assign and export lesson")
        self.assign.clicked.connect(lambda: self.run(True))
        layout.addWidget(self.assign)
        self.sync = QPushButton("Sync now")
        self.sync.clicked.connect(lambda: self.run(False))
        layout.addWidget(self.sync)
        self.status = QLabel("Choose the parent directory of to_phone and from_phone.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.timer = QTimer(self)
        self.timer.timeout.connect(lambda: self.run(False))
        self.finished.connect(self.timer.stop)
        self.assign.setEnabled(False)
        self.sync.setEnabled(False)
        saved = self.settings.value(self.key, "")
        if saved:
            self.open_directory(saved)

    def choose(self):
        path = QFileDialog.getExistingDirectory(self, "Mobile exchange")
        if path:
            self.open_directory(path)

    def open_directory(self, path):
        try:
            self.exchange = MobileExchange(self.repo, Path(path))
        except (ValueError, OSError, SQLAlchemyError) as exc:
            self.status.setText(str(exc))
            return
        self.settings.setValue(self.key, path)
        self.directory.setText(path)
        self.assign.setEnabled(True)
        self.sync.setEnabled(True)
        self.run(False)
        self.timer.start(10000)

    def run(self, assign):
        if not self.exchange:
            return
        try:
            if assign:
                self.exchange.assign(self.lesson_id, self.devices.currentData())
            count, errors = self.exchange.sync()
            with self.repo.session.begin():
                row = self.repo.session.get(Assignment, self.lesson_id)
                device = row.device if row else ""
            self.owner.setText("Active device: " + (device or "Desktop"))
            selected = self.devices.currentData()
            self.devices.clear()
            self.devices.addItem("Desktop (revoke mobile assignment)", "")
            devices = set(self.exchange.devices())
            if device:
                devices.add(device)
            for uid in sorted(devices):
                self.devices.addItem(uid, uid)
            self.devices.setCurrentIndex(max(0, self.devices.findData(
                device if selected is None or assign else selected)))
            self.status.setText(f"Imported: {count} · Issues: {len(errors)} · Every 10 s while open\n"
                                + "\n".join(f"{k}: {v}" for k, v in list(errors.items())[:5]))
        except (ValueError, OSError, SQLAlchemyError) as exc:
            self.repo.session.rollback()
            self.status.setText(str(exc))
