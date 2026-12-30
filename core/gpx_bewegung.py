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

# core/gpx_bewegung.py
"""
Bewegungsdaten aus der GPX berechnen (ab 7.08) - fuer Export2GoPro.

Nur fuer Quellen OHNE Gyrodaten (reines Video, Gyroflow, andere Kamera). Hat
die Quelle welche, werden immer diese genommen (core/export2gopro).

Aus der Fahrt kommen: Richtungsaenderung -> Gieren, Steigung -> Nicken,
Kurve und Tempo -> Schraeglage, dazu Laengsbeschleunigung und Schwerkraft.
Dazu kommt eine kuenstliche Vibration, in der Staerke wie an einer MISSION 1
am Rad gemessen (GX050011.MP4). Ueber die Bildruhe sagen diese Daten nichts.

Achsen und Vorzeichen, gemessen an HERO10 und MISSION 1 (beide gleich):
x rechts, y unten, z hinten; GRAV zeigt nach oben, also (0, -1, 0).
ACCL und GYRO stehen in der Reihenfolge y, x, z. CORI dreht Welt -> Kamera.
IORI * CORI ist die geglaettete Ausrichtung.

Bewusst ohne numpy: das gibt es nur im Voice-Zusatzpaket.
Alle Zeiten sind Ausgabesekunden. Bei einer Geschwindigkeit > 1 kommen die
Punkte schon gestaucht herein, die Bewegung wird dadurch von selbst schneller.
"""

import bisect
import cmath
import math
import random
import struct
from operator import mul

G = 9.81
PAKET_S = 1.001
RASTER_S = 0.05            # Raster der Fahrtwerte
BILDER = 30                # CORI/IORI/GRAV je Paket
PROBEN = 200               # ACCL/GYRO je Paket: abwechselnd 200 und 201
NEIGUNG_MAX = math.radians(35)
V_MIN = 1.5                # m/s: darunter ist die Richtung nur GPS-Rauschen
V_BEZUG = 5.8              # m/s: bei diesem Tempo gilt die gemessene Vibration

SKALA_ACCL, SKALA_GYRO, SKALA_Q = 417, 939, 32767

# RMS je Frequenzband (Hz), Reihenfolge der Achsen x, y, z
_WACKELN = (((0.1, 1), (1, 3), (3, 8)),                      # rad/s
            ((.017, .024, .036), (.03, .127, .082), (.03, .088, .028)))
_GYRO_HOCH = (((8, 15), (15, 30), (30, 60), (60, 95)),       # rad/s
              ((.048, .064, .114, .138), (.041, .023, .024, .016),
               (.016, .018, .036, .048)))
_ACCL = (((0.1, 1), (1, 3), (3, 8), (8, 15), (15, 30), (30, 60), (60, 95)),
         ((.08, .396, .661, .557, .367, 1.006, 1.139),       # m/s2
          (.05, .245, .71, 1.927, 2.897, 2.838, 1.182),
          (.05, .457, 1.192, .797, 1.747, 3.028, 3.92)))


def _fft(a):
    n = len(a)
    if n == 1:
        return a
    g, u = _fft(a[0::2]), _fft(a[1::2])
    h = n // 2
    t = [cmath.exp(2j * math.pi * k / n) * u[k] for k in range(h)]
    return [g[k] + t[k] for k in range(h)] + [g[k] - t[k] for k in range(h)]


def _rauschen(rng, n, rate, baender, rms, integral=False):
    """n Werte bandbegrenztes Rauschen, nahtlos wiederholbar.
    integral: das Zeitintegral davon (Winkel statt Drehrate)."""
    spek = [0j] * n
    for (lo, hi), r in zip(baender, rms):
        ks = range(max(1, math.ceil(lo * n / rate)),
                   min(n // 2, math.ceil(hi * n / rate)))
        if not ks:
            continue
        s = r / math.sqrt(len(ks))
        for k in ks:
            c = complex(rng.gauss(0, s), rng.gauss(0, s))
            spek[k] = c / (2j * math.pi * k * rate / n) if integral else c
    return [z.real for z in _fft(spek)]


def _glatt(u, dauer_s, schritt_s, fortsetzen=False):
    """Gleitendes Mittel (Hann). Am Rand wird der letzte Wert gehalten, mit
    fortsetzen punktgespiegelt - dann behaelt eine Strecke ihr Tempo."""
    k = min(int(dauer_s / schritt_s / 2), len(u) - 1)
    if k < 1:
        return list(u)
    h = [0.5 - 0.5 * math.cos(2 * math.pi * (i + 1) / (2 * k + 2))
         for i in range(2 * k + 1)]
    s = sum(h)
    h = [x / s for x in h]
    if fortsetzen:
        p = ([2 * u[0] - u[i] for i in range(k, 0, -1)] + list(u)
             + [2 * u[-1] - u[-1 - i] for i in range(1, k + 1)])
    else:
        p = [u[0]] * k + list(u) + [u[-1]] * k
    w = 2 * k + 1
    return [sum(map(mul, h, p[i:i + w])) for i in range(len(u))]


def _ableitung(u, dt):
    n = len(u)
    if n < 2:
        return [0.0] * n
    return ([(u[1] - u[0]) / dt]
            + [(u[i + 1] - u[i - 1]) / (2 * dt) for i in range(1, n - 1)]
            + [(u[-1] - u[-2]) / dt])


def _grenze(x, m):
    return max(-m, min(m, x))


def _qm(a, b):
    w, x, y, z = a
    c, d, e, f = b
    return (w * c - x * d - y * e - z * f, w * d + x * c + y * f - z * e,
            w * e - x * f + y * c + z * d, w * f + x * e - y * d + z * c)


def _fahrtwerte(punkte, von, bis, zeiten, faktor):
    """(tempo, gierrate, steigung) im Raster fuer EIN Stueck zwischen zwei
    Schnitten. Nur Punkte dieses Stuecks: am Schnitt springt die Position."""
    null = [0.0] * len(zeiten)
    eigen = []
    for p in punkte:
        if von - 1e-9 <= p[0] <= bis + 1e-9 and (not eigen or p[0] > eigen[-1][0]):
            eigen.append(p)
    if len(eigen) < 2 or not zeiten:
        return null, list(null), list(null)
    la0, lo0 = eigen[0][1], eigen[0][2]
    kx, ky = 111320.0 * math.cos(math.radians(la0)), 110850.0
    pt = [p[0] for p in eigen]
    xyz = [((p[2] - lo0) * kx, (p[1] - la0) * ky, p[3]) for p in eigen]
    reihen = ([], [], [])
    for t in zeiten:
        # Ausserhalb der Punkte wird mit dem letzten Tempo fortgesetzt.
        i = min(max(bisect.bisect_right(pt, t) - 1, 0), len(pt) - 2)
        f = (t - pt[i]) / (pt[i + 1] - pt[i])
        f = min(max(f, -3.0), 4.0)
        for r, a, b in zip(reihen, xyz[i], xyz[i + 1]):
            r.append(a + (b - a) * f)
    x, y, z = (_glatt(r, 3.0 / faktor, RASTER_S, True) for r in reihen)
    vx, vy, vz = (_ableitung(r, RASTER_S) for r in (x, y, z))
    ax, ay = _ableitung(vx, RASTER_S), _ableitung(vy, RASTER_S)
    tempo, gier, steig, letzte = [], [], [], 0.0
    for i in range(len(zeiten)):
        v = math.hypot(vx[i], vy[i])
        tempo.append(v)
        if v >= V_MIN:
            # Kurs = atan2(vx, vy), im Uhrzeigersinn positiv
            gier.append(_grenze((vy[i] * ax[i] - vx[i] * ay[i]) / (v * v),
                                1.5 * faktor))
            letzte = _grenze(vz[i] / v, 0.35)
        else:
            gier.append(0.0)
        steig.append(letzte)
    return tempo, gier, steig


class GpxBewegung:
    """Berechnet fuer die ganze Ausgabe; paket(i) liefert die Stroeme."""

    def __init__(self, punkte, video_s, grenzen=(), faktor=1.0):
        """punkte:  [(rel_s, lat, lon, ele), ...] in Ausgabesekunden
        grenzen: Ausgabesekunden der Schnitte (ohne Anfang und Ende)"""
        self.video_s = video_s
        f = max(1.0, float(faktor))
        n = max(2, int(math.ceil(video_s / RASTER_S)) + 1)
        punkte = sorted(punkte)
        innen = sorted({g for g in grenzen if 0.05 < g < video_s - 0.05})
        # Punkte genau auf dem Schnitt gehoeren zu keiner Seite eindeutig.
        punkte = [p for p in punkte
                  if not any(abs(p[0] - g) < 0.02 for g in innen)]
        raender = [0.0] + innen + [video_s + RASTER_S * 2]
        tempo, gier, steig = [], [], []
        i = 0
        for a, b in zip(raender, raender[1:]):
            zeiten = []
            while i < n and (i * RASTER_S < b or b == raender[-1]):
                zeiten.append(i * RASTER_S)
                i += 1
            t, g, s = _fahrtwerte(punkte, a, b, zeiten, f)
            tempo += t
            gier += g
            steig += s
        # Laengsbeschleunigung vor dem Glaetten begrenzen: am Schnitt springt
        # das Tempo. Danach alles ueber die Schnitte hinweg glaetten.
        laengs = _glatt([_grenze(a, 6.0) for a in _ableitung(tempo, RASTER_S)],
                        1.0 / f, RASTER_S)
        gier = _glatt(gier, 1.5 / f, RASTER_S)
        steig = _glatt(steig, 4.0 / f, RASTER_S)
        tempo = _glatt(tempo, 1.0, RASTER_S)
        kurs, k = [], 0.0
        for g in gier:
            kurs.append(k)
            k += g * RASTER_S
        lage = [NEIGUNG_MAX * math.tanh(math.atan(v * g / G) / NEIGUNG_MAX)
                for v, g in zip(tempo, gier)]

        rng = random.Random(708)
        rate = BILDER / PAKET_S
        self._bilder = nb = int(math.ceil(video_s * rate)) + 2
        wn = 4096
        wack = [_rauschen(rng, wn, rate, _WACKELN[0], r, True) for r in _WACKELN[1]]
        self._n = 16384
        pr = (PROBEN + 0.5) / PAKET_S
        self._gh = [_rauschen(rng, self._n, pr, _GYRO_HOCH[0], r) for r in _GYRO_HOCH[1]]
        self._ah = [_rauschen(rng, self._n, pr, _ACCL[0], r) for r in _ACCL[1]]

        self._cori, self._staerke, linear = [], [], []
        for b in range(nb):
            pos = min(b / rate / RASTER_S, n - 1.001)
            j = int(pos)
            r = pos - j

            def bei(u):
                return u[j] + (u[j + 1] - u[j]) * r
            st = min(max(bei(tempo) / V_BEZUG, 0.12), 1.4)
            m = b % wn
            nick = math.atan(bei(steig)) + wack[0][m] * st
            gi = bei(kurs) + wack[1][m] * st
            schraeg = bei(lage)
            roll = -schraeg + wack[2][m] * st
            q = _qm((math.cos(nick / 2), math.sin(nick / 2), 0.0, 0.0),
                    (math.cos(gi / 2), 0.0, math.sin(gi / 2), 0.0))
            self._cori.append(_qm((math.cos(roll / 2), 0.0, 0.0,
                                   math.sin(roll / 2)), q))
            self._staerke.append(st)
            linear.append((G * math.tan(schraeg) * math.cos(roll), bei(laengs)))

        # Schwerkraft: (0, -1, 0) durch CORI in die Kamera gedreht
        self._grav = [(-2 * (x * y - w * z), -(1 - 2 * (x * x + z * z)),
                       -2 * (y * z + w * x)) for w, x, y, z in self._cori]
        self._accl = [(G * gx + quer, G * gy, G * gz - laeng)
                      for (gx, gy, gz), (quer, laeng) in zip(self._grav, linear)]
        # Drehrate zwischen zwei Bildern
        self._rate = []
        for a, b in zip(self._cori, self._cori[1:]):
            d = _qm(b, (a[0], -a[1], -a[2], -a[3]))
            s = 2 * rate * (1 if d[0] >= 0 else -1)
            self._rate.append((d[1] * s, d[2] * s, d[3] * s))
        self._rate.append(self._rate[-1])
        weich = [_glatt([q[j] for q in self._cori], 1.5, 1 / rate) for j in range(4)]
        self._iori = []
        for q, *s in zip(self._cori, *weich):
            norm = math.sqrt(sum(x * x for x in s)) or 1.0
            self._iori.append(_qm(tuple(x / norm for x in s),
                                  (q[0], -q[1], -q[2], -q[3])))

    def paket(self, i, dauer_s=PAKET_S):
        """[(schluessel, werte_je_probe, anzahl, bytes), ...] fuer Paket i."""
        teil = min(1.0, dauer_s / PAKET_S)
        voll = PROBEN + i % 2
        np_, nb = max(1, round(voll * teil)), max(1, round(BILDER * teil))
        b0 = i * BILDER
        zaehler = i * PROBEN + i // 2
        letzte = self._bilder - 2
        accl, gyro = [], []
        gh, ah, wrap = self._gh, self._ah, self._n
        for k in range(np_):
            pos = b0 + k * BILDER / voll
            b = min(int(pos), letzte)
            r = min(pos - b, 1.0)
            st = self._staerke[b]
            m = (zaehler + k) % wrap
            ax, ay, az = self._accl[b]
            bx, by, bz = self._accl[b + 1]
            accl += (ay + (by - ay) * r + ah[1][m] * st,
                     ax + (bx - ax) * r + ah[0][m] * st,
                     az + (bz - az) * r + ah[2][m] * st)
            wx, wy, wz = self._rate[b]
            gyro += (wy + gh[1][m] * st, wx + gh[0][m] * st, wz + gh[2][m] * st)
        bild = range(b0, b0 + nb)

        def packen(werte, skala):
            return struct.pack(f">{len(werte)}h", *(
                max(-32767, min(32767, round(w * skala))) for w in werte))

        def je_bild(reihe):
            return packen([w for b in bild for w in reihe[min(b, letzte + 1)]],
                          SKALA_Q)
        return [(b"ACCL", 3, np_, packen(accl, SKALA_ACCL)),
                (b"GYRO", 3, np_, packen(gyro, SKALA_GYRO)),
                (b"CORI", 4, nb, je_bild(self._cori)),
                (b"IORI", 4, nb, je_bild(self._iori)),
                (b"GRAV", 3, nb, je_bild(self._grav))]
