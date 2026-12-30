# -*- coding: utf-8 -*-
#
# This file is part of KVRouite.
#
# Copyright (C) 2026 by Bernd Eller
#
# KVRouite is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# KVRouite is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with KVRouite. If not, see <https://www.gnu.org/licenses/>.
#

# views/export_bestaetigung.py
"""
Das Fenster vor dem Export im Encode-Mode (ab 7.0).

Bis 7.0 fragte der Export nur "Are you sure?". Seit die Seite Audio den
Verkehrsdaempfer und den Voice Remover hat, entscheidet ein Haken dort ueber
Minuten Rechenzeit, und man sah beim Klick auf Export nicht, was eingestellt
ist. Hier steht es auf einen Blick: die Encoder-Einstellungen, wie sie das
Setup gespeichert hat, und die drei Schalter der Tonspur zum direkten
Umschalten - Audio, Verkehr, Stimmen. Was hier umgeschaltet wird, wird in
die Einstellungen geschrieben, genau wie ein OK im Encoder Setup; die Seite
Audio zeigt danach dasselbe. Der Knopf "Encoder Setup..." oeffnet das
volle Setup, danach wird die Uebersicht neu gelesen.

Der Zeithinweis beim Voice Remover ist grob: auf der CPU dauert das Trennen
etwa so lang wie der Ton, dazu das Auslesen jeder Datei.
"""

import math
import threading

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QGridLayout, QGroupBox, QLabel, QCheckBox,
    QPushButton, QDialogButtonBox, QHBoxLayout, QSlider, QDoubleSpinBox,
    QSpinBox, QLineEdit
)

from core import encoder_presets
from core import framerate
from core import stimme


class ExportBestaetigung(QDialog):
    """Rueckgabe wie QDialog.exec(): Accepted heisst Export starten."""

    def __init__(self, parent=None, gesamt_sekunden=0.0, dateien=1,
                 sprechstellen=None, fahrzeugstellen=0, export2gopro=False,
                 gopro_punkte=None, gopro_quellen=None, gopro_dauern=None,
                 gopro_schnitte=None):
        """sprechstellen: (Anzahl, Sekunden) der markierten Stellen, oder
        None wenn keine gesetzt sind - dann trennt der Voice Remover im
        ganzen behaltenen Material.
        export2gopro: aufgerufen ueber das Menue "Export2GoPro..." - dann
        steht ein Hinweis auf die GoPro-Telemetrie im Fenster, und es gibt
        die Geschwindigkeit (gopro_punkte: die GPX-Punkte des Exports,
        [(rel_s, lat, lon, ele), ...], fuer die Kennzahlen).
        gopro_quellen: die Quelldateien - das Fenster zeigt, ob ihre
        Gyrodaten genommen oder aus der GPX berechnet werden.
        gopro_dauern, gopro_schnitte: Laenge jeder Quelldatei und die
        Schnitte [(von, bis), ...] in Rohsekunden, fuer "Check Score".
        Nach Accepted steht der gewaehlte Faktor in self.faktor und in
        self.gyro_aus_gpx, ob die Gyrodaten aus der GPX kommen sollen, in
        self.lrv_erstellen, ob die LRV dazukommt."""
        super().__init__(parent)
        self._export2gopro = bool(export2gopro)
        self._punkte = list(gopro_punkte or [])
        self._score_dateien = list(zip(gopro_quellen or [], gopro_dauern or []))
        self._score_schnitte = list(gopro_schnitte or [])
        self.faktor = 1.0
        self.gyro_aus_gpx = False
        self.lrv_erstellen = True
        self.setWindowTitle("Export2GoPro - Encode-Mode" if self._export2gopro
                            else "Export - Encode-Mode")
        self.settings = QSettings("KVRouite", "KVRouite")
        self._gesamt = float(gesamt_sekunden or 0.0)
        self._dateien = max(1, int(dateien or 1))
        self._sprechstellen = sprechstellen
        self._fahrzeugstellen = int(fahrzeugstellen or 0)

        aussen = QVBoxLayout(self)
        hinweis = QLabel("The final video is created now; changes are no "
                         "longer possible afterwards. These are the settings "
                         "it will be encoded with:", self)
        hinweis.setWordWrap(True)
        aussen.addWidget(hinweis)

        # (A) Video - nur Anzeige
        self.video_gruppe = QGroupBox("Video", self)
        self.video_grid = QGridLayout(self.video_gruppe)
        self._video_labels = {}
        for zeile, (schluessel, name) in enumerate((
                ("res", "Resolution"), ("container", "Container"),
                ("hw", "Hardware"), ("crf", "CRF"), ("preset", "Preset"),
                ("bitrate_mbps", "Bitrate"), ("fps", "FPS"), ("xfade", "X-Fade"))):
            self.video_grid.addWidget(QLabel(name + ":", self.video_gruppe), zeile, 0)
            wert = QLabel("", self.video_gruppe)
            wert.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self.video_grid.addWidget(wert, zeile, 1)
            self._video_labels[schluessel] = wert
        self.video_grid.setColumnStretch(1, 1)
        aussen.addWidget(self.video_gruppe)

        # (B) Audio - die drei Schalter
        audio_gruppe = QGroupBox("Audio", self)
        agrid = QGridLayout(audio_gruppe)
        self.audio_check = QCheckBox("Audio track", audio_gruppe)
        self.audio_info = QLabel("", audio_gruppe)
        self.traffic_check = QCheckBox("Damp passing vehicles", audio_gruppe)
        self.traffic_info = QLabel("", audio_gruppe)
        self.voice_check = QCheckBox("Remove voices", audio_gruppe)
        self.voice_info = QLabel("", audio_gruppe)
        for zeile, (check, info) in enumerate((
                (self.audio_check, self.audio_info),
                (self.traffic_check, self.traffic_info),
                (self.voice_check, self.voice_info))):
            info.setStyleSheet("color: gray;")
            info.setWordWrap(True)
            agrid.addWidget(check, zeile, 0)
            agrid.addWidget(info, zeile, 1)
        agrid.setColumnStretch(1, 1)
        aussen.addWidget(audio_gruppe)

        # (C) Export2GoPro (Menue, core/export2gopro, ab 7.07): nur Hinweis
        if self._export2gopro:
            # Breiter, damit die Texte weniger Zeilen brauchen.
            self.setMinimumWidth(620)
            gopro_gruppe = QGroupBox("Export2GoPro", self)
            glayout = QVBoxLayout(gopro_gruppe)
            gopro_info = QLabel(
                "After the export, GPS telemetry from the GPX (cut to the "
                "video, as with Export GPX) and the GoPro identity are added "
                "to the MP4, so that it is accepted like a GoPro file. This "
                "takes a few seconds; the video itself is not changed.",
                gopro_gruppe)
            gopro_info.setWordWrap(True)
            glayout.addWidget(gopro_info)
            self._gyro_bauen(gopro_quellen, gopro_gruppe, glayout)
            # Bei jedem Export wieder an - wie die anderen Haken hier.
            self.lrv_check = QCheckBox("Create LRV", gopro_gruppe)
            self.lrv_check.setToolTip(
                "The small low-res video every GoPro writes next to its MP4\n"
                "(GL######.LRV). Without the tick only the MP4 is created.")
            self.lrv_check.setChecked(True)
            self.lrv_check.toggled.connect(self._lrv_schalten)
            glayout.addWidget(self.lrv_check)
            aussen.addWidget(gopro_gruppe)
            aussen.addWidget(self._tempo_gruppe_bauen())

        # Lite: Tonspur und Daempfer gehen ueberall, nur "Remove voices"
        # braucht das Voice-Zusatzpaket - ohne es bleibt der Schalter grau.
        self._voice_ok, self._voice_grund = stimme.verfuegbar()
        if not self._voice_ok:
            self.voice_check.setEnabled(False)

        # Knoepfe
        zeile = QHBoxLayout()
        self.btn_setup = QPushButton("Encoder Setup...", self)
        zeile.addWidget(self.btn_setup)
        zeile.addStretch(1)
        knoepfe = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        knoepfe.button(QDialogButtonBox.Ok).setText("Export")
        zeile.addWidget(knoepfe)
        aussen.addLayout(zeile)

        knoepfe.accepted.connect(self._on_export)
        knoepfe.rejected.connect(self.reject)
        self.btn_setup.clicked.connect(self._on_setup)
        self.audio_check.toggled.connect(self._schalter_nachziehen)
        self.traffic_check.toggled.connect(self._schalter_nachziehen)
        self.voice_check.toggled.connect(self._schalter_nachziehen)

        self.lesen()

    # ---------------------------
    def lesen(self):
        """Alles aus den Einstellungen in die Anzeige."""
        w = encoder_presets.aus_einstellungen()
        hw = str(w.get("hw", "none"))
        anzeige = {
            "res": f"{w.get('res_w')}x{w.get('res_h')}",
            "container": str(w.get("container", "")),
            "hw": "CPU" if hw in ("none", "", "CPU") else hw,
            "crf": str(w.get("crf", "")),
            "preset": str(w.get("preset", "")),
            # 0 ist "Off" im Encoder Setup; die CPU benutzt die Bitrate nicht.
            "bitrate_mbps": ("not used (CPU)" if hw in ("none", "", "CPU")
                             else "Off" if not w.get("bitrate_mbps")
                             else f"{w.get('bitrate_mbps')} Mbit/s"),
            # Die Rate liegt als Bruch in den Einstellungen ("30000/1001");
            # angezeigt wird sie wie im Encoder Setup ("29.97").
            "fps": framerate.anzeige(*framerate.parsen(str(w.get("fps", "30")))),
            "xfade": f"{w.get('xfade')} s",
        }
        for schluessel, label in self._video_labels.items():
            label.setText(anzeige.get(schluessel, ""))

        for check in (self.audio_check, self.traffic_check, self.voice_check):
            check.blockSignals(True)
        self.audio_check.setChecked(bool(int(w.get("audio", 1))))
        self.traffic_check.setChecked(bool(int(w.get("traffic", 0))))
        self.voice_check.setChecked(bool(int(w.get("voice", 0))) and self._voice_ok)
        for check in (self.audio_check, self.traffic_check, self.voice_check):
            check.blockSignals(False)
        self._modell = str(w.get("voice_model", stimme.VORGABE))
        self._kbps = w.get("audio_kbps", 128)
        self._daempfer = w.get("traffic_db", 12)
        self._fuell_hz = int(w.get("traffic_fill_hz", 0) or 0)
        self._fuell_pct = int(w.get("traffic_fill_pct", 100))
        self._schalter_nachziehen()

    # ---------------------------------------------------- Gyrodaten (7.08)
    def _gyro_bauen(self, quellen, gruppe, layout):
        """Anzeige, woher die Gyrodaten kommen, und der Haken dazu.

        Es gilt fuer den ganzen Export: alles aus den Metadaten oder alles
        aus der GPX. Fehlen sie in einer Quelle, geht nur die GPX - der Haken
        ist dann gesetzt und grau. Er wird bewusst nicht gespeichert."""
        from core import export2gopro
        self._gyro_fehlt = export2gopro.ohne_bewegungsdaten(
            list(dict.fromkeys(quellen or [])))
        self.gyro_info = QLabel("", gruppe)
        self.gyro_info.setWordWrap(True)
        self.gyro_info.setTextFormat(Qt.RichText)
        layout.addWidget(self.gyro_info)
        self.gyro_check = QCheckBox("Calculate gyro from the GPX instead of "
                                    "using the metadata", gruppe)
        self.gyro_check.setToolTip(
            "For cameras with bad gyro data. Applies to all videos of this "
            "export\nand is off again the next time.")
        if self._gyro_fehlt:
            self.gyro_check.setChecked(True)
            self.gyro_check.setEnabled(False)
        self.gyro_check.toggled.connect(self._gyro_anzeigen)
        reihe = QHBoxLayout()
        reihe.addWidget(self.gyro_check)
        reihe.addStretch(1)
        reihe.addWidget(self._score_bauen(gruppe))
        layout.addLayout(reihe)
        # Platz fuer den laengeren Text freihalten: das offene Fenster
        # waechst beim Anhaken nicht mit.
        angehakt = self.gyro_check.isChecked()
        self.gyro_check.setChecked(True)
        self.gyro_info.ensurePolished()
        self.gyro_info.setMinimumHeight(self.gyro_info.heightForWidth(560))
        self.gyro_check.setChecked(angehakt)
        self._gyro_anzeigen()

    # ------------------------------------- Stabilization Score (7.09)
    def _score_bauen(self, gruppe):
        """Der Knopf "Check Score" (core/stabilitaet).

        Gerechnet wird erst auf Klick: das Lesen der Gyrodaten dauert bei
        langen Fahrten ein bis zwei Minuten. Gelesene Dateien bleiben bis zum
        Programmende gemerkt - dann rechnet der Knopf ohne Klick mit. Der
        Faden schreibt nur in sein lauf-dict, die Anzeige holt es sich per
        Timer: so kann er ein geschlossenes Fenster nicht mehr treffen."""
        self._score_lauf = None
        self._score_werte = {}          # (aus_gpx, faktor) -> Score
        self._score_roh = None          # (hz, werte) der Metadaten, geschnitten
        self.score_knopf = QPushButton("Check Score", gruppe)
        self.score_knopf.setAutoDefault(False)
        self.score_knopf.setMinimumWidth(150)
        self.score_knopf.setToolTip(
            "Estimates the Stabilization Score of the Rouvy Route Creator "
            "for this export\n(minimum 2.5). It is an estimate, the real "
            "score can differ.\nWith metadata the source videos are read "
            "first; this can take a few minutes.\nClick again to stop.")
        self.score_knopf.setEnabled(bool(self._score_dateien))
        self.score_knopf.clicked.connect(self._score_klick)
        self._score_takt = QTimer(self)
        self._score_takt.setInterval(150)
        self._score_takt.timeout.connect(self._score_abholen)
        # Beim Ziehen am Regler erst rechnen, wenn er kurz steht.
        self._score_warten = QTimer(self)
        self._score_warten.setSingleShot(True)
        self._score_warten.setInterval(200)
        self._score_warten.timeout.connect(self._score_sofort)
        self.finished.connect(lambda _e: self._score_stopp())
        return self.score_knopf

    def _score_text(self, text, farbe=""):
        self.score_knopf.setText(text)
        self.score_knopf.setStyleSheet(
            f"color: white; background: {farbe}; font-weight: bold; "
            "padding: 4px 10px; border-radius: 4px;" if farbe else "")

    def _score_stopp(self):
        if self._score_lauf:
            self._score_lauf["stopp"].set()
            self._score_lauf = None
        self._score_takt.stop()
        self._score_warten.stop()

    def _score_anzeigen(self):
        """Nach jeder Aenderung (Haken, Faktor): Wert zeigen, falls bekannt."""
        if not hasattr(self, "_score_warten"):
            return
        gpx = self.gyro_check.isChecked()
        if self._score_lauf:
            # Metadaten lesen haengt nicht am Faktor - weiterlaufen lassen.
            if not gpx and not self._score_lauf["gpx"]:
                return
            self._score_stopp()
        self._score_warten.stop()
        schl = (gpx, self.faktor)
        if schl in self._score_werte:
            self._score_zeigen(self._score_werte[schl])
            return
        self._score_text("Check Score")
        if not gpx and self._score_dateien:
            self._score_warten.start()

    def _score_zeigen(self, wert):
        from core import stabilitaet
        if wert is None:
            self._score_text("Score: n/a")
            return
        wert = round(wert, 1)
        self._score_text(f"Score: ~{wert:.1f}", "#2e7d32"
                         if wert >= stabilitaet.MINDEST else "#c62828")

    def _score_sofort(self):
        """Metadaten schon gelesen? Dann ohne Klick rechnen (unter 1 s)."""
        from core import stabilitaet
        if self._score_lauf or self.gyro_check.isChecked():
            return
        try:
            if self._score_roh is None:
                if not stabilitaet.ist_gelesen([p for p, _d in self._score_dateien]):
                    return
                self._score_roh = stabilitaet.schwenken_quellen(
                    self._score_dateien, self._score_schnitte)
            wert = stabilitaet.score(*self._score_roh, self.faktor)
        except Exception as e:
            print(f"[Export2GoPro] Score estimate failed: {e}")
            self._score_text("Score: n/a")
            return
        self._score_werte[(False, self.faktor)] = wert
        self._score_zeigen(wert)

    def _score_klick(self):
        from core import stabilitaet
        if self._score_lauf:
            self._score_stopp()
            self._score_text("Check Score")
            return
        gpx, faktor = self.gyro_check.isChecked(), self.faktor
        if (gpx, faktor) in self._score_werte:
            return
        self._score_warten.stop()
        dateien, schnitte = self._score_dateien, self._score_schnitte
        punkte = self._punkte
        lauf = {"gpx": gpx, "faktor": faktor, "stopp": threading.Event(),
                "text": "Calculating...", "fertig": False}

        def arbeit():
            try:
                if gpx:
                    gesamt = sum(d for _p, d in dateien)
                    laenge = sum(b - a for a, b in
                                 stabilitaet.behalten(gesamt, schnitte))
                    lauf["wert"] = stabilitaet.score(*stabilitaet.schwenken_gpx(
                        punkte, laenge, schnitte, gesamt, faktor))
                else:
                    lauf["roh"] = stabilitaet.schwenken_quellen(
                        dateien, schnitte, lauf["stopp"].is_set,
                        lambda i, n: lauf.update(text=f"Reading {i}/{n}..."))
            except stabilitaet.Abgebrochen:
                pass
            except Exception as e:
                lauf["fehler"] = str(e)
            lauf["fertig"] = True

        self._score_lauf = lauf
        self._score_text(lauf["text"])
        threading.Thread(target=arbeit, name="kvrouite-score", daemon=True).start()
        self._score_takt.start()

    def _score_abholen(self):
        lauf = self._score_lauf
        if not lauf:
            self._score_takt.stop()
            return
        if not lauf["fertig"]:
            self._score_text(lauf["text"])
            return
        self._score_takt.stop()
        self._score_lauf = None
        if "fehler" in lauf:
            print(f"[Export2GoPro] Score estimate failed: {lauf['fehler']}")
            self._score_text("Score: n/a")
        elif lauf["gpx"]:
            self._score_werte[(True, lauf["faktor"])] = lauf["wert"]
            self._score_anzeigen()
        elif "roh" in lauf:
            self._score_roh = lauf["roh"]
            self._score_sofort()

    def _lrv_schalten(self, an):
        self.lrv_erstellen = bool(an)

    def _gyro_anzeigen(self, *_a):
        self.gyro_aus_gpx = self.gyro_check.isChecked()
        self._score_anzeigen()
        if not self.gyro_aus_gpx:
            self.gyro_info.setText("<b>Gyro: from the metadata of the source "
                                   "video</b>")
            self.gyro_info.setStyleSheet("")
            return
        grund = ("The source video contains no gyro metadata."
                 if self._gyro_fehlt else
                 "The gyro metadata of the source video is NOT used.")
        self.gyro_info.setText(
            "<b>Gyro: CALCULATED FROM THE GPX, not from metadata</b><br>"
            + grund + " The stabilization rating then says nothing about how "
            "steady the picture really is.")
        self.gyro_info.setStyleSheet(
            "background: #fff3cd; color: #664d03; "
            "border: 1px solid #e0b400; padding: 6px;")

    # ------------------------------------------------- Geschwindigkeit (7.08)
    def _tempo_gruppe_bauen(self):
        """Faktor (Regler und Feld), Ziellaenge, Grenze und die Kennzahlen.

        Es gibt bewusst keine feste Hoechstlaenge: die erlaubte Videolaenge
        der Plattformen aendert sich. Man sieht, was der Faktor aus der
        Fahrt macht, und entscheidet selbst."""
        from core import export2gopro
        self._e2g = export2gopro
        gruppe = QGroupBox("Speed (video and GPS together)", self)
        grid = QGridLayout(gruppe)

        self.tempo_regler = QSlider(Qt.Horizontal, gruppe)
        self.tempo_regler.setRange(int(export2gopro.FAKTOR_MIN * 100),
                                   int(export2gopro.FAKTOR_MAX * 100))
        self.tempo_feld = QDoubleSpinBox(gruppe)
        self.tempo_feld.setRange(export2gopro.FAKTOR_MIN, export2gopro.FAKTOR_MAX)
        self.tempo_feld.setSingleStep(0.05)
        self.tempo_feld.setDecimals(2)
        self.tempo_feld.setSuffix(" x")
        # Der Haken schaltet das Tempo frei. Er ist bei jedem Export wieder
        # aus: ein gemerkter Faktor von der letzten Fahrt beschleunigte sonst
        # die naechste ungewollt.
        self.tempo_check = QCheckBox("Speed factor:", gruppe)
        self.tempo_check.setToolTip("Tick to change the speed. Without the "
                                    "tick the export keeps 1.00 x.")
        grid.addWidget(self.tempo_check, 0, 0)
        grid.addWidget(self.tempo_regler, 0, 1)
        grid.addWidget(self.tempo_feld, 0, 2)

        # Ziellaenge in ganzen Minuten - genauer braucht es niemand, und
        # "89" tippt sich leichter als "1:29:00".
        self.ziel_feld = QSpinBox(gruppe)
        self.ziel_feld.setRange(1, 9999)
        self.ziel_feld.setSuffix(" min")
        self.ziel_feld.setToolTip("Enter the wanted video length in minutes "
                                  "and press Set; the factor is calculated "
                                  "from it.")
        ziel_knopf = QPushButton("Set", gruppe)
        grid.addWidget(QLabel("Target length:", gruppe), 1, 0)
        grid.addWidget(self.ziel_feld, 1, 1)
        grid.addWidget(ziel_knopf, 1, 2)

        self.grenze_feld = QSpinBox(gruppe)
        self.grenze_feld.setRange(5, 300)
        self.grenze_feld.setSuffix(" km/h")
        self.grenze_feld.setToolTip("Stretches faster than this are listed "
                                    "below. Only a hint, nothing is limited.")
        grid.addWidget(QLabel("Mark speeds above:", gruppe), 2, 0)
        grid.addWidget(self.grenze_feld, 2, 1)

        self.tempo_info = QLabel("", gruppe)
        self.tempo_info.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.tempo_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        # Platz fuer alle sieben moeglichen Zeilen: das offene Fenster
        # waechst nicht mit, wenn beim Verstellen welche dazukommen.
        self.tempo_info.setText("\n" * 6)
        self.tempo_info.setMinimumHeight(self.tempo_info.sizeHint().height())
        self.tempo_info.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        grid.addWidget(self.tempo_info, 3, 0, 1, 3)
        grid.setColumnStretch(1, 1)

        try:
            grenze = int(self.settings.value("export2gopro/grenze_kmh", 65))
        except (TypeError, ValueError):
            grenze = 65
        self.grenze_feld.setValue(grenze)
        self._tempo_teile = (self.tempo_regler, self.tempo_feld,
                             self.ziel_feld, ziel_knopf)
        self._tempo_schalten(False)

        self.tempo_check.toggled.connect(self._tempo_schalten)
        self.tempo_regler.valueChanged.connect(
            lambda w: self._tempo_setzen(w / 100.0))
        self.tempo_feld.valueChanged.connect(self._tempo_setzen)
        self.grenze_feld.valueChanged.connect(lambda _w: self._tempo_anzeigen())
        ziel_knopf.clicked.connect(self._auf_ziel)
        # Nur Set oder Enter - nicht beim blossen Verlassen des Feldes, sonst
        # ueberschriebe es einen am Regler gewaehlten Faktor.
        self.ziel_feld.lineEdit().returnPressed.connect(self._auf_ziel)
        return gruppe

    def _tempo_schalten(self, an):
        """Haken "Speed factor": ohne ihn gilt immer 1.00 x."""
        for w in self._tempo_teile:
            w.setEnabled(bool(an))
        # Startwert ist die Laenge dieses Videos, aufgerundet.
        self.ziel_feld.setValue(math.ceil(self._laenge_roh() / 60.0 - 1e-9))
        self._tempo_setzen(1.0)

    def _tempo_setzen(self, faktor):
        e = self._e2g
        faktor = round(min(max(float(faktor), e.FAKTOR_MIN), e.FAKTOR_MAX), 2)
        self.faktor = faktor
        for w, wert in ((self.tempo_regler, int(round(faktor * 100))),
                        (self.tempo_feld, faktor)):
            w.blockSignals(True)
            w.setValue(wert)
            w.blockSignals(False)
        self._tempo_anzeigen()
        self._score_anzeigen()
        if hasattr(self, "_voice_ok"):          # erst nach dem Aufbau
            self._schalter_nachziehen()

    @staticmethod
    def _zeit(sek):
        sek = int(round(sek))
        return f"{sek // 3600}:{sek % 3600 // 60:02d}:{sek % 60:02d}"

    def _auf_ziel(self):
        sek = self.ziel_feld.value() * 60.0
        laenge = self._laenge_roh()
        if sek <= 0 or laenge <= 0:
            return
        # Aufrunden auf 0,01: das Video soll die Ziellaenge nicht
        # ueberschreiten (abgerundet wurden aus 1:29:00 sonst 1:29:16).
        self._tempo_setzen(math.ceil(laenge / sek * 100 - 1e-9) / 100)

    def _laenge_roh(self):
        if len(self._punkte) >= 2:
            return self._punkte[-1][0] - self._punkte[0][0]
        return self._gesamt

    def _tempo_anzeigen(self):
        f = self.faktor
        grenze = self.grenze_feld.value()
        w = self._e2g.tempo_werte(self._punkte, f, grenze) if self._punkte else None
        if w is None:
            self.tempo_info.setText(
                f"Video length   {self._zeit(self._gesamt)} -> "
                f"{self._zeit(self._gesamt / f)}")
            return
        zeilen = [
            f"Video length   {self._zeit(w['dauer_roh'])} -> {self._zeit(w['dauer'])}",
            f"Average speed  {w['schnitt_kmh']:.0f} km/h",
            f"95 % below     {w['p95_kmh']:.0f} km/h",
            f"Highest (5 s)  {w['max_kmh']:.0f} km/h",
        ]
        if w["abschnitte"]:
            zeilen.append(
                f"Above {grenze} km/h  {w['abschnitte']} stretch(es), together "
                f"{self._zeit(w['ueber_s'])} ({w['ueber_anteil'] * 100:.0f} %)")
            beginn, dauer = w["laengster"]
            zeilen.append(f"  longest      {self._zeit(dauer)} from "
                          f"{self._zeit(beginn)} in the video")
        else:
            zeilen.append(f"Above {grenze} km/h  none")
        if f > 1.0:
            zeilen.append("No audio track at a factor above 1.00 x.")
        self.tempo_info.setText("\n".join(zeilen))

    def _schalter_nachziehen(self, *_a):
        # Beschleunigt gibt es keinen Ton (managers/ges_encoder_manager.
        # _beschleunigen) - die Schalter werden dann grau.
        schneller = self._export2gopro and self.faktor > 1.0
        self.audio_check.setEnabled(not schneller)
        if schneller:
            self.traffic_check.setEnabled(False)
            self.voice_check.setEnabled(False)
            self.audio_info.setText("off - no audio at a speed factor above 1.00 x")
            self.traffic_info.setText("")
            self.voice_info.setText("")
            return
        audio = self.audio_check.isChecked()
        self.traffic_check.setEnabled(audio)
        self.voice_check.setEnabled(audio and self._voice_ok)
        self.audio_info.setText(f"AAC {self._kbps} kbit/s" if audio
                                else "no sound track, as before 7.0")
        minuten = self._gesamt / 60.0
        if not audio:
            self.traffic_info.setText("")
            self.voice_info.setText("")
            return
        if self.traffic_check.isChecked():
            fuellung = f"fill {self._fuell_pct} %" + (
                f" below {self._fuell_hz} Hz" if self._fuell_hz else "")
            if self._fahrzeugstellen:
                self.traffic_info.setText(
                    f"{self._fahrzeugstellen} marked vehicle stretch(es), "
                    f"damper {self._daempfer} dB, {fuellung}")
            else:
                self.traffic_info.setText(
                    "no vehicle stretches marked - nothing to damp (mark "
                    "them on page A of the video control: [-, -], Vehicle)")
        else:
            self.traffic_info.setText("off")
        if not self._voice_ok:
            self.voice_info.setText("not available: " + self._voice_grund)
        elif self.voice_check.isChecked():
            name = stimme.MODELLE.get(self._modell, (None, self._modell))[1]
            if self._sprechstellen and self._sprechstellen[0] > 0:
                anzahl, sekunden = self._sprechstellen
                self.voice_info.setText(
                    f"{name} - only in the {anzahl} marked stretch(es), "
                    f"{sekunden:.0f} s of audio; on the CPU this takes roughly "
                    f"as long as that audio lasts (cached afterwards)")
            else:
                self.voice_info.setText(
                    f"{name} - no stretches marked, so ALL kept material is "
                    f"separated; on the CPU this takes roughly as long as the "
                    f"audio lasts, here about {minuten:.0f} min (cached "
                    f"afterwards). Mark the stretches with voices (video "
                    f"control, page A) to limit it.")
        else:
            self.voice_info.setText("off")

    def _on_setup(self):
        # Import hier, nicht am Modulkopf: encoder_setup_dialog wird vom
        # Hauptfenster geladen, und ein Kreis beim Import waere die Folge.
        from views.encoder_setup_dialog import EncoderSetupDialog
        dlg = EncoderSetupDialog(self)
        dlg.exec()
        self.lesen()

    def _on_export(self):
        """Die drei Schalter in die Einstellungen - wie ein OK im Setup.
        Ohne Voice-Zusatz bleibt "voice" unangetastet; der Export liest die
        Verfuegbarkeit selbst (mainwindow.on_render_clicked)."""
        self.settings.setValue("encoder/audio", 1 if self.audio_check.isChecked() else 0)
        self.settings.setValue("encoder/traffic", 1 if self.traffic_check.isChecked() else 0)
        if self._voice_ok:
            self.settings.setValue("encoder/voice", 1 if self.voice_check.isChecked() else 0)
        if self._export2gopro:
            self.settings.setValue("export2gopro/grenze_kmh", self.grenze_feld.value())
        self.accept()
