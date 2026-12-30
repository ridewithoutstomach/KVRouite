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

# core/stabilitaet.py
"""
Den "Stabilization Score" des Rouvy Route Creator (RRC) vor dem Rendern
schaetzen (ab 7.09) - fuer das Fenster von Export2GoPro.

RRC veroeffentlicht die Formel nicht. Diese hier ist an sechs Messungen
angepasst (29./30.12.2026, zwei Fahrten mit einer HERO10, eine davon mit
Geschwindigkeit 1,55) und trifft sie auf etwa 0,1. Gemessen ist auch:
  - es zaehlt nur das Gyroskop, davon nur die erste Achse (Schwenken nach
    links und rechts); ACCL, CORI, IORI, Nicken und Kippen aendern nichts
  - schnelles Vibrieren und gleichmaessiges Drehen aendern nichts
Formel: 5 x Anteil der 2-Sekunden-Abschnitte, in denen das Schwenken
zwischen 0,3 und 3 Hz ruhig ist (Streuung unter GRENZE Grad/s).

Eine Geschwindigkeit f macht jede Bewegung f-mal so schnell und f-mal so
stark. Statt die Daten umzurechnen, werden hier Filter, Abschnitt und
Grenze durch f geteilt bzw. damit malgenommen - das Ergebnis ist dasselbe,
und der Faktor laesst sich ohne neues Lesen aendern.

Bewusst ohne numpy: das gibt es nur im Voice-Zusatzpaket.
"""

import array
import math
import os
import struct

from core import export2gopro
from core import gpx_bewegung

MINDEST = 2.5              # darunter lehnt RRC ab (Stand 12/2026)
TIEF_HZ, HOCH_HZ = 3.0, 0.3
ABSCHNITT_S = 2.0
GRENZE = 8.4               # Grad/s

_GELESEN = {}              # (pfad, groesse, mtime) -> (hz, array); bis Programmende


class Abgebrochen(Exception):
    pass


def _schluessel(pfad):
    st = os.stat(pfad)
    return pfad, st.st_size, st.st_mtime_ns


def ist_gelesen(pfade):
    try:
        return all(_schluessel(p) in _GELESEN for p in pfade)
    except OSError:
        return False


def lesen(pfad, abbruch=None):
    """(hz, Schwenken in Grad/s) einer Quelldatei, rund 50 Werte je Sekunde.
    Das Lesen dauert: die Pakete liegen ueber die ganze Datei verstreut."""
    schl = _schluessel(pfad)
    if schl in _GELESEN:
        return _GELESEN[schl]

    def pruefen():
        if abbruch and abbruch():
            raise Abgebrochen()
    tel = export2gopro._QuellTelemetrie(pfad, je_paket=pruefen)
    werte = array.array("f")
    for p in tel.pakete:
        for k, t in export2gopro._klv_liste(p, 8, len(p)):
            if k != b"STRM":
                continue
            teile = export2gopro._klv_liste(t, 8, len(t))
            if not teile or teile[-1][0] != b"GYRO":
                continue
            d = teile[-1][1]
            anzahl = struct.unpack(">H", d[6:8])[0]
            skala = 939.0
            for k2, t2 in teile:
                if k2 == b"SCAL":
                    skala = float(struct.unpack(">h", t2[8:10])[0]) or skala
            roh = struct.unpack(f">{3 * anzahl}h", d[8:8 + 6 * anzahl])[::3]
            mal = math.degrees(1.0) / skala / 4.0
            werte.extend(sum(roh[i:i + 4]) * mal
                         for i in range(0, anzahl - 3, 4))
    if not werte or tel.ende <= 0:
        raise export2gopro.Export2GoProFehler(
            f"no gyro data in {os.path.basename(pfad)}")
    _GELESEN[schl] = (len(werte) / tel.ende, werte)
    return _GELESEN[schl]


def behalten(gesamt_s, schnitte):
    """Die behaltenen Bereiche [(von, bis), ...] in Rohsekunden."""
    aus, pos = [], 0.0
    for a, b in sorted((float(a), float(b)) for a, b in schnitte):
        if a - pos > 0.05:
            aus.append((pos, a))
        pos = max(pos, b)
    if gesamt_s - pos > 0.05:
        aus.append((pos, gesamt_s))
    return aus


def schwenken_quellen(dateien, schnitte, abbruch=None, fortschritt=None):
    """(hz, werte) des geschnittenen Videos, noch ohne Geschwindigkeit.
    dateien: [(pfad, dauer_s), ...]; fortschritt(nummer, anzahl)."""
    gelesen = []
    for i, (pfad, _dauer) in enumerate(dateien):
        if fortschritt:
            fortschritt(i + 1, len(dateien))
        gelesen.append(lesen(pfad, abbruch))
    hz = gelesen[0][0]
    aus = array.array("f")
    for a, b in behalten(sum(d for _p, d in dateien), schnitte):
        pos = 0.0
        for (_pfad, dauer), (rate, werte) in zip(dateien, gelesen):
            von, bis = max(a, pos) - pos, min(b, pos + dauer) - pos
            pos += dauer
            if bis <= von:
                continue
            if abs(rate - hz) < 0.01 * hz:
                aus.extend(werte[int(von * rate):int(bis * rate)])
            else:                      # andere Kamera: auf dieselbe Rate
                aus.extend(werte[min(len(werte) - 1, int((von + k / hz) * rate))]
                           for k in range(int((bis - von) * hz)))
    return hz, aus


def schwenken_gpx(punkte, laenge_s, schnitte, gesamt_s, faktor):
    """(hz, werte) der aus der GPX berechneten Daten, SCHON beschleunigt -
    wie sie Export2GoPro mit "Calculate gyro from the GPX" schreibt."""
    f = float(faktor)
    grenzen, t = [], 0.0
    for a, b in behalten(gesamt_s, schnitte)[:-1]:
        t += b - a
        grenzen.append(t / f)
    bew = gpx_bewegung.GpxBewegung(
        [(float(p[0]) / f,) + tuple(p[1:]) for p in punkte],
        laenge_s / f, grenzen, f)
    return (gpx_bewegung.BILDER / gpx_bewegung.PAKET_S,
            [math.degrees(r[1]) for r in bew._rate])


def _filter(x, hz, grenz_hz, hoch):
    """Butterworth 2. Ordnung."""
    w = math.tan(math.pi * min(grenz_hz, 0.45 * hz) / hz)
    n = 1.0 / (1.0 + math.sqrt(2.0) * w + w * w)
    b0 = n if hoch else w * w * n
    b1 = -2.0 * b0 if hoch else 2.0 * b0
    a1, a2 = 2.0 * (w * w - 1.0) * n, (1.0 - math.sqrt(2.0) * w + w * w) * n
    z1 = z2 = 0.0
    aus = []
    for v in x:
        y = b0 * v + z1
        z1 = b1 * v - a1 * y + z2
        z2 = b0 * v - a2 * y
        aus.append(y)
    return aus


def score(hz, werte, faktor=1.0):
    """Der geschaetzte Score, 0 bis 5, oder None (zu kurz)."""
    f = float(faktor)
    y = _filter(_filter(werte, hz, TIEF_HZ / f, False), hz, HOCH_HZ / f, True)
    k = int(round(ABSCHNITT_S * f * hz))
    anzahl = len(y) // k if k > 1 else 0
    if not anzahl:
        return None
    grenze2, ruhig = (GRENZE / f) ** 2, 0
    for i in range(0, anzahl * k, k):
        s = y[i:i + k]
        m = math.fsum(s) / k
        if math.fsum(v * v for v in s) / k - m * m <= grenze2:
            ruhig += 1
    return 5.0 * ruhig / anzahl
