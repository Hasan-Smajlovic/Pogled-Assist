"""Render deterministic screenshots of the main UI surfaces without hardware."""

from __future__ import annotations

import argparse
import itertools
import os
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

if os.name == "nt":
    font_directory = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if font_directory.is_dir():
        os.environ.setdefault("QT_QPA_FONTDIR", str(font_directory))

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, Qt, Signal
from PySide6.QtWidgets import QApplication, QProgressBar, QPushButton, QWidget

from pogled_assist import toolbar as toolbar_module
from pogled_assist.interaction.mouse_controller import GazeSettings
from pogled_assist.keyboard_layouts import ARABIC_MARKS, ARABIC_SCRIPT, LETTER_GROUPS_LAYOUT
from pogled_assist.release_update import ReleaseCheckResult, StableVersion
from pogled_assist.speech.audio_cache import AudioCache
from pogled_assist.speech.eleven_account import ElevenAccount
from pogled_assist.speech.elevenlabs import ENV_OVERRIDES
from pogled_assist.speech.speech_library import PhraseRecord, SpeechLibrary, default_categories
from pogled_assist.speech.speech_service import SpeechSettings
from pogled_assist.speech.voice_state import ACTIVE_PLAYBACK_STATES, VoiceState
from pogled_assist.suggestions.learning import LearningStore
from pogled_assist.suggestions.model import WordModel
from pogled_assist.suggestions.text import START
from pogled_assist.tracking import gaze_check_session
from pogled_assist.tracking.feedback import TrackingNotice
from pogled_assist.tracking.status import TrackingState, TrackingStatus
from pogled_assist.ui import settings_window as settings_module
from pogled_assist.ui import sidebar_panel as sidebar_module
from pogled_assist.ui.diagnostic_recordings import DiagnosticRecordings
from pogled_assist.ui.gaze_check_window import GazeCheckWindow
from pogled_assist.ui.gaze_feedback import set_gaze_feedback, set_gaze_paused
from pogled_assist.ui.interaction_overlay import InteractionOverlayWindow
from pogled_assist.ui.keyboard_window import KeyboardWindow
from pogled_assist.ui.recording_badge import RecordingIndicator
from pogled_assist.ui.settings_window import SettingsServices, SettingsWindow
from pogled_assist.ui.speech_surface import SPEECH_STYLE
from pogled_assist.ui.speech_window import SpeechWindow
from scripts.ui.capture_diagnostics import CaptureDiagnostics
from scripts.ui.capture_gaze_check import CaptureGazeCheck
from scripts.ui.capture_pointer_overlays import CapturePointerOverlays
from scripts.ui.capture_speech_voices import CaptureSpeechVoices
from scripts.ui.gallery import GROUPS, gallery_content, group_for, page_html, select_names


class PreviewAppBar:
    supported = False

    def register(self, *_args: object, **_kwargs: object) -> bool:
        return False

    def unregister(self) -> None:
        return None

    def set_position(self, *_args: object) -> None:
        return None


class PreviewReleaseManager(QObject):
    check_started = Signal()
    check_completed = Signal(object)
    check_failed = Signal(str)
    supported = True
    installed_version = StableVersion(0, 3, 5)

    def check(self) -> None:
        self.check_started.emit()
        self.check_completed.emit(
            ReleaseCheckResult(
                self.installed_version,
                StableVersion(0, 4, 0),
                (
                    StableVersion(0, 4, 0),
                    self.installed_version,
                    StableVersion(0, 3, 4),
                    StableVersion(0, 1, 0),
                ),
            )
        )


class PreviewInput:
    def foreground_window(self) -> None:
        return None

    def belongs_to_current_process(self, _hwnd: object) -> bool:
        return False

    def cursor_position(self) -> tuple[int, int]:
        return 640, 360


class PreviewCredentials:
    def read(self):
        return ""


class PreviewSpeech(QObject):
    playback_changed = Signal(int, str)
    voice_changed = Signal(int, object)
    test_finished = Signal(int, str)
    available = True

    def __init__(self) -> None:
        super().__init__()
        self.request_id = 0
        self.playback_state = "stopped"
        self._settings = SpeechSettings()
        self.voice_state = VoiceState()
        self.audio_cache = AudioCache(None)
        self.account = ElevenAccount(self, store=PreviewCredentials())
        self.account.configure(self._settings)

    def set_saved_texts(self, _texts) -> None:
        return None

    @property
    def is_busy(self):
        return self.playback_state in ACTIVE_PLAYBACK_STATES

    @property
    def settings(self) -> SpeechSettings:
        return replace(self._settings)

    def update_settings(self, settings: SpeechSettings) -> None:
        self._settings = replace(settings)
        self.account.configure(self._settings)

    def speak(self, _text: str, settings: SpeechSettings | None = None) -> bool:
        if settings is not None:
            self._settings = replace(settings)
        return True

    def stop(self) -> None:
        return None


class PreviewAlarmSound(QObject):
    failed = Signal(str)

    def start(self) -> bool:
        return True

    def stop(self) -> None:
        return None

    @property
    def last_error(self) -> str | None:
        return None


class PreviewSuggestionService(QObject):
    predictions_ready = Signal(object, int, object)
    status_changed = Signal(str)
    storage_finished = Signal(bool)

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        super().__init__()
        self.store = LearningStore()
        self.store.learn_text("Ćevapi džez kahva ljeto njiva šetnja")
        self._model = WordModel(
            {
                ("selam",): 100,
                ("ja",): 90,
                ("kako",): 80,
                ("može",): 70,
                ("hvala",): 60,
                ("želim",): 50,
                ("vodu",): 40,
                (START, "selam"): 1000,
                (START, "ja"): 900,
                (START, "kako"): 800,
                (START, "može"): 700,
                (START, "hvala"): 600,
                ("želim", "vodu"): 1000,
            }
        )

    @property
    def status(self) -> str:
        return self.store.error

    def request(self, owner: object, revision: int, text: str) -> None:
        self.predictions_ready.emit(
            owner, revision, self._model.predict(text, self.store.snapshot())
        )

    def persist(self) -> None:
        return None

    def forget(self, word: str) -> None:
        self.store.forget(word)
        self.storage_finished.emit(True)

    def retry(self) -> None:
        self.storage_finished.emit(True)

    def close(self) -> None:
        return None


class PreviewRecordings(DiagnosticRecordings):
    """Keep synthetic recording badges: no background scan of the developer's logs."""

    def load(self) -> None:
        return None

    def poll(self) -> None:
        return None


class PreviewLibraryStore:
    read_error = False

    def __init__(self, phrases: list[PhraseRecord]) -> None:
        self._library = SpeechLibrary(
            categories=default_categories(),
            phrases=phrases,
        )

    def load(self) -> SpeechLibrary:
        return self._library

    def save(self, _library: SpeechLibrary) -> bool:
        return True


class PreviewHotbar(toolbar_module.HotbarWindow):
    def _start_services(self) -> None:
        self._tracking_status.set_tracking_status(
            TrackingStatus(TrackingState.CONNECTED, "UI preview")
        )
        self._tracking_status.set_eye_status(True, True)
        self._tracking_status.handle_gaze(0.5, 0.5, 0)
        self._set_status("UI preview: hardware and Windows input are disabled.")


def _capture_widget(
    app: QApplication,
    widget: QWidget,
    output_dir: Path,
    name: str,
    size: tuple[int, int],
) -> Path:
    width, height = size
    # Re-show reused native windows to settle child visibility. An active gaze
    # check must stay shown: Windows can emit a resize on re-show and end it.
    keep_shown = (
        isinstance(widget, GazeCheckWindow)
        and widget.isVisible()
        and widget._phase in ("precision", "trial", "free")
    )
    if not keep_shown:
        widget.hide()
    widget.resize(width, height)
    if not keep_shown:
        widget.show()
    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    widget.resize(width, height)
    if widget.layout() is not None:
        # Reused native windows can retain the previous tab's cached geometry.
        widget.layout().invalidate()
        widget.layout().activate()
    _freeze_busy_indicators(widget)
    widget.repaint()
    app.processEvents()

    image_path = output_dir / f"{name}.png"
    # A first native grab can finish pending child visibility/layout changes.
    widget.grab()
    app.processEvents()
    pixmap = widget.grab()
    if pixmap.isNull() or not pixmap.save(str(image_path), "PNG", 80):
        raise RuntimeError(f"Could not render UI snapshot: {name}")
    return image_path


def _freeze_busy_indicators(widget: QWidget) -> None:
    # An indeterminate bar animates with elapsed time, so two renders of one state differ.
    for bar in widget.findChildren(QProgressBar):
        if bar.minimum() == bar.maximum() == 0:
            bar.setRange(0, 3)
            bar.setValue(1)


def _write_gallery(output_dir: Path, snapshots: list[tuple[str, Path]]) -> Path:
    gallery_path = output_dir / "index.html"
    images = {path.stem: title for title, path in snapshots}
    gallery_path.write_text(
        page_html("Pogled Assist UI preview", gallery_content(images)), encoding="utf-8"
    )
    return gallery_path


def capture_ui(
    output_dir: Path,
    *,
    width: int = 1280,
    height: int = 720,
    profile: str = "core",
    groups: tuple[str, ...] = (),
) -> list[Path]:
    selected = select_names(profile, groups)
    output_dir.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication(["capture-ui"])
    session = _CaptureSession(app, output_dir, (width, height), selected, groups)
    with ExitStack() as stack:
        for active_patch in session.patches():
            stack.enter_context(active_patch)
        try:
            session.capture_hotbar()
            session.capture_settings()
            session.capture_selection_progress()
            session.capture_pointer_overlays()
            session.capture_gaze_check()
            session.capture_diagnostics()
            session.capture_speech()
            session.capture_sidebars()
            session.capture_arabic()
        finally:
            session.close()
    # Remove only known screenshots omitted by this successful capture. Never
    # recursively clean a caller-provided output directory or unrelated files.
    retained = {path.stem for _, path in session.snapshots}
    for name in session.encountered - retained:
        (output_dir / f"{name}.png").unlink(missing_ok=True)
    _write_gallery(output_dir, session.snapshots)
    return [path for _, path in session.snapshots]


def _synthetic_identity():
    numbers = itertools.count(1)
    return lambda: str(UUID(int=next(numbers)))


def _synthetic_timestamp():
    start = datetime(2026, 1, 15, 10, 30, tzinfo=timezone(timedelta(hours=1)))
    seconds = itertools.count()
    return lambda: (start + timedelta(seconds=30 * next(seconds))).isoformat(
        timespec="milliseconds"
    )


class _CaptureSession(
    CaptureGazeCheck, CaptureSpeechVoices, CaptureDiagnostics, CapturePointerOverlays
):
    """Keep preview windows alive until all states have been captured."""

    def __init__(
        self,
        app: QApplication,
        output_dir: Path,
        size: tuple[int, int],
        selected: frozenset[str] | None,
        groups: tuple[str, ...],
    ) -> None:
        self.app = app
        self.output_dir = output_dir
        self.size = size
        self.gaze_settings = GazeSettings()
        self.speech_settings = SpeechSettings()
        self.widgets: list[QWidget] = []
        self.snapshots: list[tuple[str, Path]] = []
        self.selected = selected
        self.groups = groups
        self.encountered: set[str] = set()
        self.prepared: set[QWidget] = set()

    def patches(self) -> tuple:
        return (
            patch.dict(
                os.environ,
                dict.fromkeys(ENV_OVERRIDES, ""),
            ),
            patch.object(toolbar_module, "DiagnosticRecordings", PreviewRecordings),
            patch.object(toolbar_module, "WindowsAppBar", PreviewAppBar),
            patch.object(toolbar_module, "WindowsInputController", PreviewInput),
            patch.object(toolbar_module, "SpeechService", PreviewSpeech),
            patch.object(toolbar_module, "SuggestionService", PreviewSuggestionService),
            patch.object(
                toolbar_module,
                "load_app_settings",
                return_value=(self.gaze_settings, self.speech_settings),
            ),
            patch.object(sidebar_module, "WindowsAppBar", PreviewAppBar),
            patch.object(settings_module, "is_windows_startup_enabled", return_value=False),
            patch.object(ElevenAccount, "refresh_subscription", return_value=None),
            # Fixed report ids and times keep unchanged screens byte-identical between
            # CI runs, so PR galleries can show only the screens that changed.
            patch.object(gaze_check_session, "identity", _synthetic_identity()),
            patch.object(gaze_check_session, "timestamp", _synthetic_timestamp()),
        )

    def capture(
        self, widget: QWidget, name: str, title: str, *, size: tuple[int, int] | None = None
    ) -> None:
        width, height = self.size if size is None else size
        self.encountered.add(name)
        selected_name = self.selected is None or name in self.selected
        selected_group = not self.groups or group_for(name) in self.groups
        if not (selected_name and selected_group):
            # State setup later in the sequence can rely on this window's geometry.
            # Do not grab or encode an image for omitted states.
            if widget not in self.prepared:
                widget.resize(width, height)
                widget.show()
                self.prepared.add(widget)
            # Deferred state setup (for example fixation initialization) still
            # needs Qt dispatch even when this particular image is not selected.
            self.app.processEvents()
            return
        self.prepared.add(widget)
        path = _capture_widget(self.app, widget, self.output_dir, name, (width, height))
        self.snapshots.append((title, path))

    def capture_hotbar(self) -> None:
        hotbar = PreviewHotbar()
        self.widgets.append(hotbar)
        size = min(self.size[0], 1280), hotbar.BAR_HEIGHT
        self.capture(hotbar, "hotbar", "Hotbar", size=size)
        hotbar._recording_badge.set_status(
            {"busy": True, "remaining_seconds": 83, "state": "recording"}
        )
        self.capture(hotbar, "hotbar-recording", "Hotbar: passive recording status", size=size)
        hotbar._recording_badge.set_status(None)
        with patch.object(toolbar_module, "save_app_settings", return_value=False):
            hotbar._save_settings()
        self.capture(hotbar, "hotbar-unsaved-settings", "Hotbar: settings not saved", size=size)
        hotbar._settings_button.setText("Postavke")
        for state, name, title in (
            (TrackingState.CONNECTED, "hotbar-paused", "Hotbar: one eye unavailable"),
            (TrackingState.WAITING, "hotbar-waiting", "Hotbar: waiting for fresh data"),
            (TrackingState.RETRYING, "hotbar-retrying", "Hotbar: device not connected"),
            (TrackingState.SIMULATING, "hotbar-simulation", "Hotbar: mouse simulation"),
        ):
            hotbar._tracking_status.set_tracking_status(TrackingStatus(state))
            hotbar._tracking_status.set_eye_status(False, True)
            self.capture(hotbar, name, title, size=size)
        for name, detail in (
            ("eye-loss", "Lijevo —   Desno ✓"),
            ("paused", "Isporuka pogleda pauzirana"),
            ("disconnected", "Veza je prekinuta"),
        ):
            hotbar._tracking_status.set_tracking_status(
                TrackingStatus(TrackingState.SIMULATING, detail)
            )
            self.capture(
                hotbar, f"hotbar-simulation-{name}", f"Hotbar: simulated {name}", size=size
            )
        status = hotbar._tracking_status
        status.set_tracking_status(TrackingStatus(TrackingState.CONNECTED))
        status.set_eye_tracking_policy("any")
        status.set_eye_status(True, False)
        status.handle_gaze(0.5, 0.5, 0)
        self.capture(hotbar, "hotbar-one-eye-ready", "Hotbar: one-eye selection ready", size=size)
        status._last_gaze_at = None
        status._refresh()
        self.capture(hotbar, "hotbar-one-eye-waiting", "Hotbar: one eye without gaze", size=size)
        status.set_eye_tracking_policy("hold")
        status.set_holding(True)
        self.capture(hotbar, "hotbar-selection-held", "Hotbar: selection on hold", size=size)

    def capture_selection_progress(self) -> None:
        scene = QWidget()
        scene.setObjectName("speechWindow")
        scene.setStyleSheet(SPEECH_STYLE)
        self.widgets.append(scene)
        button = QPushButton("H", scene)
        button.setObjectName("groupButton")
        button.setGeometry(200, 120, 240, 120)
        set_gaze_feedback(button, True)
        overlay = InteractionOverlayWindow()
        overlay.setParent(scene, Qt.Widget)
        overlay._timer.timeout.disconnect(overlay._tick)
        overlay.show_progress(QPoint(320, 180), 0.65, "Pogledaj")
        self.capture(scene, "selection-progress", "Speech selection: calm ring", size=(640, 360))
        overlay.set_paused(True)
        set_gaze_paused(button, True)
        self.capture(scene, "selection-held", "Speech selection: paused ring", size=(640, 360))
        overlay.show_progress(QPoint(320, 180), 0.0, "Pogledaj")
        overlay.set_paused(True)
        self.capture(
            scene,
            "selection-pause-held",
            "Speech selection: completed pause, zero fill",
            size=(640, 360),
        )

    def capture_settings(self) -> None:
        suggestions = PreviewSuggestionService()
        releases = PreviewReleaseManager()
        self.settings = SettingsWindow(
            self.gaze_settings,
            self.speech_settings,
            services=SettingsServices(
                suggestions=suggestions,
                update_manager=releases,
                account=ElevenAccount(suggestions, store=PreviewCredentials()),
                clear_audio=lambda: True,
            ),
        )
        self.widgets.append(self.settings)
        size = min(self.size[0], 1280), min(self.size[1], 720)
        for index, name, title in (
            (0, "settings-general", "Settings: general"),
            (1, "settings-gaze", "Settings: gaze"),
            (2, "settings-speech", "Settings: speech"),
            (3, "settings-support", "Settings: support"),
        ):
            self.settings._select_tab(index)
            self.capture(self.settings, name, title, size=size)
        self.settings._select_tab(1)
        self.settings._recording_badge.set_status(
            {"busy": True, "state": "recording", "remaining_seconds": 83}
        )
        self.capture(self.settings, "settings-recording", "Settings: recording status", size=size)
        self.settings._recording_badge.set_status(None)
        for policy, name, title in (
            ("hold", "settings-gaze-hold", "Settings: brief interruption"),
            ("any", "settings-gaze-one-eye", "Settings: one-eye selection"),
        ):
            combo = self.settings._gaze_page._policy_combo
            combo.setCurrentIndex(combo.findData(policy))
            self.capture(self.settings, name, title, size=size)
        combo.setCurrentIndex(combo.findData("both"))
        self.settings._gaze_page.show_tab(2)
        self.capture(
            self.settings, "settings-gaze-stability", "Settings: edge stability", size=size
        )
        self.settings._adjust_edge_hold(-120)
        self.capture(
            self.settings, "settings-gaze-stability-off", "Settings: edge tolerance off", size=size
        )
        self.settings._adjust_edge_hold(120)
        self.settings._gaze_page.show_tab(1)
        self.capture(
            self.settings, "settings-gaze-pointer", "Settings: pointer and check", size=size
        )
        self.settings._gaze_page.show_tab(0)
        self.settings._select_tab(2)
        for state in ("preparing", "speaking"):
            self.settings.set_speech_playback_state(state)
            self.capture(
                self.settings, f"settings-speech-{state}", f"Speech settings: {state}", size=size
            )
        self.settings.set_speech_playback_state("finished")
        self.capture_eleven_settings(size)
        self.settings._open_learning()
        self.capture(self.settings, "settings-learned-words", "Settings: learned words", size=size)
        self.settings._select_tab(1)
        self.settings.set_save_error(True)
        self.capture(self.settings, "settings-save-error", "Settings: save failed", size=size)
        self.settings.set_save_error(False)
        self.capture_release_settings(size)

    def capture_release_settings(self, size: tuple[int, int]) -> None:
        self.settings._select_tab(0)
        row = self.settings._general_page._update_row
        row._version_combo.setCurrentIndex(3)
        self.capture(
            self.settings, "settings-older-version", "Settings: older version selected", size=size
        )
        row._request_update()
        self.capture(
            self.settings,
            "settings-version-preparing",
            "Settings: downloading selected version",
            size=size,
        )
        row.confirm_restart()
        self.capture(
            self.settings, "settings-version-warning", "Settings: unsaved input warning", size=size
        )
        row.show_error("Provjera paketa nije uspjela. Trenutna verzija ostaje dostupna.")
        row._check_failed(
            "Provjera verzija nije uspjela. Provjerite internet vezu i pokušajte ponovo."
        )
        self.capture(
            self.settings, "settings-version-error", "Settings: version check failed", size=size
        )

    def capture_speech(self) -> None:
        # Eleven phrases show a full first page and the list paging controls.
        sample_phrases = [
            PhraseRecord("Trebam pomoć", 8),
            PhraseRecord("Molim vas sačekajte", 5),
            PhraseRecord("Hvala", 3),
            PhraseRecord("Upali televizor", 2),
            PhraseRecord("Otvori prozor", 2),
            PhraseRecord("Ugasi svjetlo", 1),
            PhraseRecord("Pojačaj zvuk", 1),
            PhraseRecord("Koliko je sati?", 1),
            PhraseRecord("Pozovi doktora", 1),
            PhraseRecord("Donesi mi naočale", 0),
            PhraseRecord("Želim se odmoriti", 0),
        ]
        suggestions = PreviewSuggestionService()
        suggestions.store = LearningStore()
        self.speech = SpeechWindow(
            PreviewSpeech(),
            library_store=PreviewLibraryStore(sample_phrases),
            alarm_sound=PreviewAlarmSound(),
            suggestions=suggestions,
        )
        self.widgets.append(self.speech)
        self.capture(self.speech, "speech", "Speech keyboard: all letters")
        alphabet = self.speech._speech_settings
        groups = replace(alphabet, letter_layout=LETTER_GROUPS_LAYOUT)
        self.speech.update_settings(groups)
        self.capture(self.speech, "speech-groups", "Speech: letter groups")
        self.speech._show_letter_group(0)
        self.capture(self.speech, "speech-letters", "Speech: inline letters")
        self.speech.update_settings(replace(groups, letters_per_group=12))
        self.speech._show_letter_group(0)
        self.capture(self.speech, "speech-letters-twelve", "Speech: twelve inline letters")
        self.speech.update_settings(alphabet)
        self.speech.bind_recording_indicator(RecordingIndicator(self.speech))
        self.speech._recording_badge.set_status(
            {"busy": True, "remaining_seconds": 83, "state": "recording"}
        )
        self.capture(self.speech, "speech-recording", "Speech: passive recording status")
        self.speech.update_settings(groups)
        self.speech._show_letter_group(0)
        self.capture(self.speech, "speech-recording-letters", "Speech letters: recording")
        self.speech.update_settings(alphabet)
        for state, busy, complete in (
            ("finishing", True, False),
            ("completed", False, True),
            ("interrupted", False, False),
            ("error", False, False),
        ):
            self.speech._recording_badge.set_status(
                {"id": "preview", "busy": busy, "state": state, "complete": complete}
            )
            self.capture(self.speech, f"speech-recording-{state}", f"Speech recording: {state}")
        self.speech._recording_badge.set_status(None)
        self.capture_speech_voices()
        self.capture_tracking_feedback()
        self._capture_speech_lists()
        self.speech._start_editor()
        self.capture(self.speech, "speech-editor", "Speech shared editor")
        alphabet = self.speech._speech_settings
        twelve = replace(alphabet, letter_layout=LETTER_GROUPS_LAYOUT, letters_per_group=12)
        self.speech.update_settings(twelve)
        self.speech._show_letter_group(0)
        self.capture(
            self.speech, "speech-editor-letters-twelve", "Speech editor: twelve inline letters"
        )
        self.speech.update_settings(alphabet)
        self.capture_speech_dialogs()

    def _capture_speech_lists(self) -> None:
        self.speech._view_mode = "categories"
        self.speech._show_list_level()
        self.capture(self.speech, "speech-categories", "Speech categories")
        self.speech._category_index = 0
        self.speech._view_mode = "answers"
        self.speech._show_list_level()
        self.capture(self.speech, "speech-answers", "Speech category answers")
        self.speech._view_mode = "phrases"
        self.speech._category_index = None
        self.speech._show_list_level()
        self.capture(self.speech, "phrases", "Saved phrases")
        self.speech._library_store.read_error = True
        self.speech._show_list_level()
        self.capture(
            self.speech, "speech-library-read-error", "Speech: library not loaded", size=(1280, 720)
        )
        self.speech._library_store.read_error = False
        self.speech._show_list_level()

    def capture_dialog(self, dialog: QWidget, name: str, title: str) -> None:
        self.capture(dialog, name, title, size=(dialog.width(), dialog.height()))

    def capture_tracking_feedback(self) -> None:
        self.speech._input.setText("TREBAM VODE")
        for name, notice in (
            (
                "warning",
                TrackingNotice(
                    "Desno oko se trenutno ne prati", "odabir je zaustavljen", eyes=(True, False)
                ),
            ),
            (
                "waiting",
                TrackingNotice(
                    "Čekam podatke o pogledu", "odabir je zaustavljen", "quiet", (True, True)
                ),
            ),
            ("disconnected", TrackingNotice("Uređaj nije povezan", "pokušavam ponovo", "error")),
            (
                "frequent",
                TrackingNotice(
                    "Praćenje često prekida", "provjerite položaj uređaja", eyes=(True, True)
                ),
            ),
            ("recovered", TrackingNotice("Možete nastaviti", tone="ready", eyes=(True, True))),
        ):
            self.speech.set_tracking_notice(notice, immediate=True)
            self.capture(self.speech, f"speech-tracking-{name}", f"Speech tracking: {name}")
        alphabet = self.speech._speech_settings
        self.speech.update_settings(replace(alphabet, letter_layout=LETTER_GROUPS_LAYOUT))
        self.speech._show_letter_group(0)
        self.speech.set_tracking_notice(
            TrackingNotice(
                "Desno oko se trenutno ne prati", "odabir je zaustavljen", eyes=(True, False)
            ),
            immediate=True,
        )
        self.capture(
            self.speech,
            "speech-tracking-letters",
            "Speech letters: tracking interrupted",
        )
        self.speech.update_settings(alphabet)
        self.speech._recording_badge.set_status(
            {"busy": True, "remaining_seconds": 83, "state": "recording"}
        )
        self.speech._open_clear_dialog()
        self.speech.set_tracking_notice(
            TrackingNotice(
                "Lijevo oko se trenutno ne prati", "odabir je zaustavljen", eyes=(False, True)
            ),
            immediate=True,
        )
        self.capture_dialog(
            self.speech._dialogs.confirm,
            "speech-tracking-confirm",
            "Clear message: recording and tracking interrupted",
        )
        self.speech._close_dialog()
        self.speech._recording_badge.set_status(None)
        self.speech.set_tracking_notice(None, immediate=True)
        self.speech._input.clear()

    def capture_speech_dialogs(self) -> None:
        self.speech._start_alarm()
        self.capture_dialog(self.speech._dialogs.alarm, "speech-alarm", "Speech alarm")
        self.speech._stop_alarm()
        self.speech._start_sleep()
        self.capture(self.speech._dialogs.sleep, "speech-sleep", "Speech sleep")
        self.speech._wake_from_sleep()
        self.speech._open_exit_dialog()
        self.capture_dialog(self.speech._dialogs.exit, "speech-exit", "Speech exit confirmation")
        self.speech._close_dialog()

    def _capture_sidebar_modes(self, widget, size, modes) -> None:
        for show, name, title in modes:
            if show is not None:
                show()
            self.capture(widget, name, title, size=size)

    def capture_sidebars(self) -> None:
        size = 380, self.size[1]
        self.keyboard = KeyboardWindow(self.speech_settings)
        self.widgets.append(self.keyboard)
        self._capture_sidebar_modes(
            self.keyboard,
            size,
            (
                (None, "keyboard-letters", "Keyboard: letters"),
                (self.keyboard._show_numpad, "keyboard-numpad", "Keyboard: numpad"),
                (self.keyboard._show_symbols, "keyboard-symbols", "Keyboard: symbols"),
            ),
        )
        small_groups = replace(self.speech_settings, letters_per_group=2)
        self.keyboard.update_settings(small_groups)
        self.keyboard._show_letter_groups()
        self.capture(
            self.keyboard,
            "keyboard-latin-paged",
            "Keyboard: Latin, two letters per group",
            size=(380, 640),
        )
        self.keyboard._recording_badge.set_status(
            {"busy": True, "state": "recording", "remaining_seconds": 83}
        )
        self.capture(
            self.keyboard, "keyboard-recording", "keyboard: recording status", size=(380, 640)
        )
        self.keyboard._recording_badge.set_status(None)

    def capture_arabic(self) -> None:
        # Arabic uses the same services and storage fakes, with original Unicode.
        arabic_settings = replace(self.speech_settings, keyboard_script=ARABIC_SCRIPT)
        self.settings.update_speech_settings(arabic_settings)
        self.settings._select_tab(2)
        size = min(self.size[0], 1280), min(self.size[1], 720)
        self.capture(self.settings, "settings-arabic", "Settings: Arabic", size=size)
        self.capture_arabic_speech(arabic_settings)
        self.capture_arabic_sidebars(arabic_settings)

    def capture_arabic_speech(self, settings: SpeechSettings) -> None:
        self.speech._cancel_editor()
        self.speech.update_settings(settings)
        self.speech._view_mode = "keyboard"
        self.speech._show_group_level()
        self.speech._input.setText("سَلَامٌ · SELAM · ١٢٣")
        self.capture(self.speech, "speech-arabic", "Speech: Arabic")
        self.speech._show_letter_group(0)
        self.capture(self.speech, "speech-arabic-letters", "Speech: Arabic letters")
        self.speech._show_group_level()
        self.speech._show_symbols_level()
        self.capture(self.speech, "speech-arabic-symbols", "Speech: Arabic symbols")
        mark_group = next(
            index
            for index, keys in enumerate(self.speech._symbol_groups)
            if all(key in ARABIC_MARKS for key in keys)
        )
        self.speech._show_letter_group(mark_group, symbols=True)
        self.capture(self.speech, "speech-arabic-marks", "Speech: Arabic vowel marks")
        self.speech._show_symbols_level()
        self.speech._view_mode = "phrases"
        self.speech._show_list_level()
        self.speech._start_editor()
        self.speech._input.setText("سَلَامٌ")
        self.capture(self.speech, "speech-arabic-editor", "Speech: Arabic editor")

    def capture_arabic_sidebars(self, settings: SpeechSettings) -> None:
        size = 380, self.size[1]
        self.keyboard.update_settings(settings)
        self.keyboard._show_letter_groups()
        self.capture(self.keyboard, "keyboard-arabic", "Keyboard: Arabic", size=size)
        self.keyboard._show_symbols()
        self.keyboard._group_page = 1
        self.keyboard._show_symbols()
        self.capture(
            self.keyboard, "keyboard-arabic-symbols", "Keyboard: Arabic symbols, page 2", size=size
        )

    def close(self) -> None:
        for widget in reversed(self.widgets):
            widget.close()
            widget.deleteLater()
        self.app.processEvents()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("dist/ui-preview"))
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=720)
    parser.add_argument("--profile", choices=("core", "full"), default="core")
    parser.add_argument("--group", choices=tuple(GROUPS), action="append", default=[])
    arguments = parser.parse_args()

    snapshots = capture_ui(
        arguments.output.resolve(),
        width=arguments.width,
        height=arguments.height,
        profile=arguments.profile,
        groups=tuple(arguments.group),
    )
    print(f"Rendered {len(snapshots)} UI snapshots: {arguments.output.resolve() / 'index.html'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
