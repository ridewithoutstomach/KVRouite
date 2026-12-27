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

# core/quellpfade.py
"""
Fehlende Quelldateien eines Projekts wiederfinden (ab 7.07).

Eine Projektdatei speichert absolute Pfade. Unter Linux gespeichert steht
dort "/run/media/berell/Elements/Urlaub/GX050093.MP4", unter Windows liegt
dieselbe Platte auf "F:\\Urlaub\\GX050093.MP4". Wie in Shotcut gibt der
Nutzer EINE fehlende Datei neu an; daraus wird die Ersetzung des Anfangs
abgeleitet (hier "/run/media/berell/Elements" -> "F:") und auf alle anderen
Pfade des Projekts angewendet - Folgevideos, Overlay-Bilder, die Stellen je
Datei. Nur was danach noch fehlt, muss einzeln angegeben werden.

Ohne Qt: die Fragen stellt views/mainwindow.py.
"""

import os
import re

_TRENNER = re.compile(r"[\\/]+")


def teile(pfad):
    """Pfad in Bestandteile - mit / UND \\ als Trenner, egal auf welchem
    System gespeichert wurde. Ein Laufwerk ("F:") ist ein Bestandteil, ein
    fuehrender / wird zu "" (Wurzel)."""
    pfad = str(pfad or "")
    teile_ = _TRENNER.split(pfad)
    if pfad[:1] in ("/", "\\"):
        teile_[0] = ""          # Wurzel merken: "/a/b" -> ["", "a", "b"]
    return [t for i, t in enumerate(teile_) if t or i == 0]


def _gleich(a, b):
    return a.casefold() == b.casefold()


def zusammen(teile_):
    """Bestandteile zu einem Pfad dieses Systems."""
    if not teile_:
        return ""
    if teile_[0] == "":
        return os.sep + os.sep.join(teile_[1:])
    if re.fullmatch(r"[A-Za-z]:", teile_[0]):
        return teile_[0] + os.sep + os.sep.join(teile_[1:])
    return os.path.join(*teile_)


def ersetzung(alt, neu):
    """Aus altem und neuem Pfad derselben Datei die Ersetzung des Anfangs.

    Gemeinsam ist das Ende (Dateiname, meist auch Ordner); verschieden der
    Anfang. Rueckgabe (alter_anfang, neuer_anfang) als Bestandteil-Listen,
    oder None, wenn nicht einmal der Dateiname uebereinstimmt.
    """
    a, n = teile(alt), teile(neu)
    k = 0
    while k < min(len(a), len(n)) and _gleich(a[-1 - k], n[-1 - k]):
        k += 1
    if k == 0:
        return None
    return a[:len(a) - k], n[:len(n) - k]


def anwenden(ersetzungen, pfad):
    """Den ersten Kandidaten liefern, der existiert, sonst None."""
    p = teile(pfad)
    for alt, neu in ersetzungen:
        if len(p) > len(alt) and all(_gleich(x, y) for x, y in zip(p, alt)):
            kandidat = zusammen(neu + p[len(alt):])
            if os.path.isfile(kandidat):
                return kandidat
    return None


def im_ordner(ordner, pfad):
    """Datei gleichen Namens in einem Ordner (z. B. neben der Projektdatei)."""
    if not ordner:
        return None
    kandidat = os.path.join(ordner, teile(pfad)[-1] if teile(pfad) else "")
    return kandidat if os.path.isfile(kandidat) else None


def dateiname(pfad):
    t = teile(pfad)
    return t[-1] if t else ""


def projekt_pfade(project_data):
    """(art, pfad) aller Dateien eines Projekts, je Pfad einmal.
    art: "video" (muss da sein) oder "overlay" (darf fehlen)."""
    gesehen, liste = set(), []
    for p in project_data.get("playlist", []) or []:
        if p and p not in gesehen:
            gesehen.add(p)
            liste.append(("video", p))
    for ovl in project_data.get("overlays", []) or []:
        p = ovl.get("image") if isinstance(ovl, dict) else None
        if p and p not in gesehen:
            gesehen.add(p)
            liste.append(("overlay", p))
    return liste


def projekt_umschreiben(project_data, neu_fuer):
    """Alle Pfade im Projekt nach neu_fuer {alt: neu} ersetzen (an Ort und
    Stelle). Betrifft playlist, overlays[].image und die Schluessel von
    voice_regions / vehicle_regions (je Datei). Rueckgabe: Anzahl."""
    if not neu_fuer:
        return 0
    n = 0
    pl = project_data.get("playlist", []) or []
    for i, p in enumerate(pl):
        if p in neu_fuer:
            pl[i] = neu_fuer[p]
            n += 1
    for ovl in project_data.get("overlays", []) or []:
        if isinstance(ovl, dict) and ovl.get("image") in neu_fuer:
            ovl["image"] = neu_fuer[ovl["image"]]
            n += 1
    for schluessel in ("voice_regions", "vehicle_regions"):
        stellen = project_data.get(schluessel)
        if isinstance(stellen, dict):
            project_data[schluessel] = {neu_fuer.get(k, k): v
                                        for k, v in stellen.items()}
    return n
