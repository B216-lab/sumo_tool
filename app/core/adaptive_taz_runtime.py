from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path


def install():
    try:
        from PySide6.QtCore import QEvent, QObject, QThread, QTimer, Qt
        from PySide6.QtWidgets import QCheckBox, QLineEdit, QMessageBox, QPushButton
        from app.ui import main_window
        from app.core.adaptive_taz import generate_adaptive_taz
    except (ImportError, AttributeError):
        return

    window_class = main_window.MainWindow
    if getattr(window_class, '_adaptive_taz_installed', False):
        return

    class CalibrationAdapter(QObject):
        def __init__(self, window, button, checkbox):
            super().__init__(window)
            self.window = window
            self.button = button
            self.checkbox = checkbox
            self.pending = False
            self.seen_running = False
            self.poll_count = 0
            self.timer = QTimer(self)
            self.timer.setInterval(250)
            self.timer.timeout.connect(self.monitor)

        def state_path(self):
            return Path(self.window.project.root) / '.adaptive_taz_recovery.json'

        def restore(self):
            statefile = self.state_path()
            if not statefile.is_file():
                self.pending = False
                return
            try:
                state = json.loads(statefile.read_text(encoding='utf-8'))
                project = Path(self.window.project.root)
                original = Path(state['backup'])
                for name in ('sumo.add.xml', 'sumo.add.xml.membership.json'):
                    dst = project / name
                    src = original / name
                    if src.is_file():
                        shutil.copy2(src, dst)
                    elif name not in state['present']:
                        dst.unlink(missing_ok=True)
                statefile.unlink()
                if self.checkbox is not None:
                    self.checkbox.setChecked(False)
                if hasattr(self.window, 'append_log'):
                    self.window.append_log('Исходные TAZ проекта восстановлены после калибровки.')
                if hasattr(self.window, 'refresh_status'):
                    self.window.refresh_status()
            except Exception as exc:
                if hasattr(self.window, 'append_log'):
                    self.window.append_log('Восстановление исходных TAZ: ' + str(exc))
            finally:
                self.pending = False
                self.seen_running = False
                self.timer.stop()

        def files(self):
            paths = []
            for field in self.window.findChildren(QLineEdit):
                if 'GPS' in field.placeholderText() or 'GeoJSON' in field.placeholderText():
                    paths.extend(Path(p.strip().strip('"')) for p in field.text().split(';') if p.strip())
            return [p for p in paths if p.is_file()]

        def network(self):
            if hasattr(self.window, '_current_network'):
                return Path(self.window._current_network())
            return Path(self.window.project.root) / 'network.net.xml'

        def preflight(self):
            if self.pending or self.checkbox is None or self.checkbox.isChecked():
                return True
            project = Path(self.window.project.root)
            statefile = self.state_path()
            if statefile.is_file():
                self.restore()
            saved = project / 'calibration_runs' / ('adaptive_taz_backup_' + datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
            saved.mkdir(parents=True, exist_ok=True)
            present = []
            for name in ('sumo.add.xml', 'sumo.add.xml.membership.json'):
                src = project / name
                if src.is_file():
                    shutil.copy2(src, saved / name)
                    present.append(name)
            statefile.write_text(json.dumps({'backup': str(saved), 'present': present}, ensure_ascii=False), encoding='utf-8')
            try:
                report = generate_adaptive_taz(self.network(), project / 'sumo.add.xml', self.files())
                self.checkbox.setChecked(True)
                self.pending = True
                self.seen_running = False
                self.poll_count = 0
                if hasattr(self.window, 'append_log'):
                    self.window.append_log('TAZ подобраны автоматически по структуре дорожной сети и GPS: '
                                           + str(report['zone_count']) + ' зон. Константа количества зон не используется.')
                    self.window.append_log('Групп дорог: ' + str(report['road_groups'])
                                           + '; сильносвязные направленные участки: ' + str(report['largest_scc_edges'])
                                           + '; GPS для разбиения: ' + str(report['gps_points_roughly_matched']) + '.')
                QTimer.singleShot(0, self.start_monitor)
                return True
            except Exception:
                self.restore()
                raise

        def threads(self):
            threads = [v for v in vars(self.window).values() if isinstance(v, QThread) and v.isRunning()]
            return threads

        def start_monitor(self):
            self.timer.start()
            self.monitor()

        def monitor(self):
            if not self.pending:
                self.timer.stop()
                return
            self.poll_count += 1
            threads = self.threads()
            busy = bool(getattr(self.window, '_busy', False))
            if threads or busy:
                self.seen_running = True
            if self.seen_running and not threads and not busy:
                self.restore()
                return
            if self.poll_count >= 24 and not self.seen_running:
                self.restore()

        def eventFilter(self, obj, event):
            if obj is not self.button:
                return False
            typ = event.type()
            is_mouse = typ == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton
            is_key = typ == QEvent.Type.KeyRelease and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter)
            if not (is_mouse or is_key):
                return False
            try:
                self.preflight()
            except Exception as exc:
                QMessageBox.critical(self.window, 'Автоматическое построение TAZ', str(exc))
                if hasattr(self.window, 'append_log'):
                    self.window.append_log('ОШИБКА автоматических TAZ: ' + str(exc))
                return True
            return False

    original = window_class._build_ui

    def wrapped(self):
        original(self)
        buttons = self.findChildren(QPushButton)
        calibrate = next((b for b in buttons if 'КАЛИБРОВАТЬ OD' in b.text().upper()), None)
        checkbox = next((c for c in self.findChildren(QCheckBox)
                         if 'ИСПОЛЬЗОВАТЬ' in c.text().upper() and 'TAZ' in c.text().upper()), None)
        if calibrate is None:
            return
        self._adaptive_taz_adapter = CalibrationAdapter(self, calibrate, checkbox)
        calibrate.installEventFilter(self._adaptive_taz_adapter)
        if self._adaptive_taz_adapter.state_path().is_file():
            self._adaptive_taz_adapter.restore()

    window_class._build_ui = wrapped
    window_class._adaptive_taz_installed = True
