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

# core/export2gopro.py
"""
Export2GoPro (ab 7.07): die exportierte MP4 bekommt eine GoPro-Telemetrie.

Wozu: Manche Programme und Plattformen nehmen nur Videos an, die wie eine
GoPro-Datei aussehen - mit der Telemetriespur "GoPro MET" (Format "gpmd",
GPMF-Daten mit GPS) und den GoPro-Kennungen in "udta" (FIRM, CAME, ...).
Ein geschnittenes und neu gerendertes Video hat das nicht mehr. Hier wird
es aus der GPX nachgebaut, die KVRouite ohnehin auf die Videolaenge kuerzt
(dieselben Punkte wie "Save GPX").

Vorbild ist eine Datei, die eine solche Software am 27.12.2026 angenommen
hat (mit MP4Box gebaut): Video + Spur "GoPro MET" (Medienkopf nmhd, Eintrag "gpmd") + udta
mit FIRM/LENS/CAME/SETT/MUID/GUMI/GPMF. Ton und Timecode-Spur waren nicht
noetig. Je 1,001 s ein GPMF-Paket (DEVC), wie bei der Kamera.

Bewegungsdaten (ab 7.08): Nur mit GPS bewertet die Software die
Stabilisierung mit 0 Sternen. Eine Testdatei mit denselben Bildern, aber mit
den uebrigen Stroemen einer echten GoPro (Beschleunigung, Gyroskop, Kamera-
und Bildausrichtung, Schwerkraft, ...) bekam 3,6 Sterne, das Original 3,7
(gemessen 27.12.2026). Deshalb werden diese Stroeme aus den Original-GoPros
uebernommen - paketweise und passend zu den Schnitten: jede Sekunde des
Exports bekommt die Daten der Quellsekunde, aus der ihr Bild stammt
(Zuordnung aus dem Render, managers/ges_encoder_manager.LETZTE_ZUORDNUNG).
Zeitstempel (STMP/TSMP) werden auf den Export umgerechnet. Nur GPS kommt
aus der GPX, und zwar im Format der Quellkamera: HERO11 schreibt GPS5 und
GPS9, HERO13/MAX 2/MISSION 1 nur GPS9.

Regel: Hat die Quelle Gyrodaten, werden immer diese genommen. Hat sie keine
(reines Video, Gyroflow, andere Kamera), werden sie aus der GPX berechnet
(core/gpx_bewegung). Das gilt immer fuer den ganzen Export, gemischt wird
nie: fehlen die Gyrodaten in einer Quelle, kommen alle aus der GPX. Als
Notweg bei schlechten Gyrodaten gibt es dafuer einen Haken im Exportfenster
(nur_gpx). Bei einer
Geschwindigkeit > 1 werden die echten Daten durchgehend auf die neue Zeit
umgerechnet (_umrechnen) - ganze Pakete wegzulassen, liess die Ausrichtung
an jeder Paketgrenze springen. Getestet am 28.12.2026: echte Daten 1,00x und
1,37x, berechnete 1,00x und 1,37x, alle angenommen mit 3,9 bis 4,1 Sternen.

Wie eingebaut wird - ohne MP4Box/ffmpeg, auf Linux, Windows und macOS gleich:
  1. Die GPMF-Pakete werden als eigene "mdat"-Box ans Dateiende gehaengt.
  2. Dahinter kommt ein neues "moov": das alte plus die Telemetriespur, die
     GoPro-Kennungen und die GoPro-Namen der Spuren.
  3. Erst zum Schluss wird das alte "moov" zu "free" umbenannt (4 Bytes).
Das Video selbst wird weder kopiert noch neu kodiert - das dauert Sekunden,
auch bei 11 GB. Bis Schritt 3 gilt das alte moov (es steht vor dem neuen),
danach das neue; die Datei ist also zu jedem Zeitpunkt abspielbar.
"""

import array
import bisect
import datetime
import math
import os
import struct

from core import gpx_bewegung

NS_SAMPLE_MS = 1001        # Dauer eines GPMF-Pakets in ms (wie die GoPro)
HZ = 10                    # GPS-Messungen je Paket
GPS_DOP = 150              # 1.50 - "gut", wie eine GoPro mit freier Sicht
GPS_FIX = 3                # 3D-Fix

# Firmware-Kennung -> Kameraname (DVNM im GPMF), nur fuer den Fall, dass die
# Quelle keine Telemetrie hat - sonst steht der Name dort selbst.
_MODELLE = {
    "HD9.": "HERO9 Black",
    "H21.": "HERO10 Black",
    "H22.": "HERO11 Black",
    "H23.": "HERO12 Black",
    "H24.": "HERO13 Black",
    "H26.": "MISSION 1",
}
# Ohne GoPro-Quelle: eine aktuelle Kamera (MISSION 1, nur GPS9), Firmware
# wie an einer MISSION 1 gemessen (GX050011.MP4, 27.12.2026).
VORGABE_FIRM = b"H26.02.02.02.00"
VORGABE_MODELL = "MISSION 1"
VORGABE_GPS = ("GPS9",)
GPS_FORMATE = ("GPS5", "GPS9")

# GoPro-Kennungen, die aus einer Quell-GoPro uebernommen werden.
UDTA_GOPRO = (b"FIRM", b"LENS", b"CAME", b"SETT", b"MUID", b"GUMI", b"GPMF")

# Namen der Spuren wie bei der GoPro - beim Video nach dem Codec.
_VIDEONAMEN = {b"hvc1": b"GoPro H.265", b"hev1": b"GoPro H.265",
               b"avc1": b"GoPro AVC", b"avc3": b"GoPro AVC"}
_TONNAME = b"GoPro AAC"

_BEHAELTER = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"dinf",
              b"edts", b"udta"}


class Export2GoProFehler(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Dateinamen: die LRV wird NUR ueber das GoPro-Schema gefunden
# ---------------------------------------------------------------------------
# Gemessen am 27.12.2026 mit demselben Inhalt: "final_out.mp4" +
# "final_out.LRV" -> LRV nicht gefunden; "GX010001.mp4" + "GL010001.LRV" und
# "GX999999.mp4" + "GL999999.LRV" -> erkannt. Eine so hohe Nummer vergibt
# keine Kamera, deshalb ist sie die Vorgabe.
NUMMER_VORGABE = 999999


def gopro_namen(ordner, nummer):
    """(Pfad der MP4, Pfad der LRV) fuer eine Nummer, z. B. GX999999.MP4."""
    return (os.path.join(ordner, f"GX{int(nummer):06d}.MP4"),
            os.path.join(ordner, f"GL{int(nummer):06d}.LRV"))


def nummer_frei(ordner, nummer):
    """Weder GX- noch GL-Datei dieser Nummer im Ordner - Gross-/Klein-
    schreibung egal (Windows unterscheidet sie nicht)."""
    try:
        vorhanden = {n.casefold() for n in os.listdir(ordner)}
    except OSError:
        return False
    return not any(os.path.basename(p).casefold() in vorhanden
                   for p in gopro_namen(ordner, nummer))


def freie_nummer(ordner, ab=NUMMER_VORGABE):
    """Die naechste freie Nummer, von `ab` abwaerts; None wenn keine."""
    for n in range(int(ab), 0, -1):
        if nummer_frei(ordner, n):
            return n
    return None


def _log(*args, **kwargs):
    """Vorgabe fuer log=...: holt print erst beim AUFRUF.

    Nicht log=print schreiben: das merkt sich das print vom Laden des
    Moduls. Ohne -v ist es da stummgeschaltet (KVRouite.py), und das
    Exportfenster schaltet es erst waehrend des Exports wieder ein - so
    fehlten LRV-Fortschritt und Meldungen im normalen Start.
    """
    print(*args, **kwargs)


# ---------------------------------------------------------------------------
# LRV: das kleine Vorschauvideo der GoPro
# ---------------------------------------------------------------------------
# Aufbau einer HERO11-LRV (GL010087.LRV): H.264 High, 768x432, ~3 Mbit/s,
# GOP 10 Bilder, dazu dieselbe Telemetrie und dieselben Kennungen wie die
# grosse Datei. Eine so gebaute LRV ohne Ton wurde angenommen.
LRV_BREITE, LRV_HOEHE, LRV_KBPS = 768, 432, 3000


def lrv_erzeugen(quelle, ziel, log=_log, abbruch=None, pumpen=None):
    """Aus der fertigen MP4 die LRV rendern (nur Bild, H.264 768x432).

    abbruch(): True -> abbrechen (die halbe LRV wird geloescht).
    pumpen():  wird regelmaessig gerufen (Qt-Ereignisse abarbeiten).
    """
    if os.path.exists(ziel):
        raise Export2GoProFehler(f"{ziel} already exists - not overwritten")
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    if not Gst.is_initialized():
        Gst.init(None)
    if Gst.ElementFactory.find("x264enc"):
        encoder = (f"x264enc bitrate={LRV_KBPS} key-int-max=10 "
                   "speed-preset=fast ! video/x-h264,profile=high")
    elif Gst.ElementFactory.find("openh264enc"):
        encoder = f"openh264enc bitrate={LRV_KBPS * 1000} gop-size=10"
    else:
        raise Export2GoProFehler("no H.264 encoder (x264enc/openh264enc) "
                                 "available for the LRV")
    def pfad(p):
        return p.replace("\\", "/").replace('"', '\\"')
    pipeline = Gst.parse_launch(
        f'filesrc location="{pfad(quelle)}" ! qtdemux name=d '
        'd.video_0 ! queue ! decodebin ! videoconvert ! videoscale ! '
        f'video/x-raw,width={LRV_BREITE},height={LRV_HOEHE},format=I420 ! '
        f'{encoder} ! h264parse ! mp4mux ! filesink location="{pfad(ziel)}"')
    bus = pipeline.get_bus()
    pipeline.set_state(Gst.State.PLAYING)
    fehler, abgebrochen, letzte = None, False, -1
    try:
        while True:
            if abbruch and abbruch():
                abgebrochen = True
                break
            m = bus.timed_pop_filtered(
                200 * Gst.MSECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
            if pumpen:
                pumpen()
            if m is None:
                ok, pos = pipeline.query_position(Gst.Format.TIME)
                ok2, dauer = pipeline.query_duration(Gst.Format.TIME)
                if ok and ok2 and dauer > 0:
                    zehntel = int(pos * 10 // dauer)
                    if zehntel != letzte:
                        letzte = zehntel
                        log(f"[Export2GoPro] LRV {zehntel * 10} %")
                continue
            if m.type == Gst.MessageType.ERROR:
                fehler = m.parse_error()[0].message
            break
    finally:
        pipeline.set_state(Gst.State.NULL)
    if abgebrochen or fehler:
        try:
            os.remove(ziel)          # nur die eigene, halbe LRV
        except OSError:
            pass
        raise Export2GoProFehler("LRV stopped" if abgebrochen
                                 else f"LRV failed: {fehler}")
    log(f"[Export2GoPro] LRV written: {os.path.basename(ziel)}")


# ---------------------------------------------------------------------------
# MP4-Boxen lesen und schreiben
# ---------------------------------------------------------------------------
def _boxen(f, start, ende):
    """(typ, offset, kopflaenge, groesse) der Boxen zwischen start und ende."""
    o = start
    while o + 8 <= ende:
        f.seek(o)
        sz, typ = struct.unpack(">I4s", f.read(8))
        kopf = 8
        if sz == 1:
            sz = struct.unpack(">Q", f.read(8))[0]
            kopf = 16
        elif sz == 0:
            sz = ende - o
        if sz < kopf:
            raise Export2GoProFehler(f"damaged box {typ!r} at {o}")
        yield typ, o, kopf, sz
        o += sz


class _Box:
    """Eine Box im Speicher: Behaelter mit Kindern oder Blatt mit Daten."""

    def __init__(self, typ, daten=b"", kinder=None):
        self.typ = typ
        self.daten = daten
        self.kinder = kinder

    def kind(self, typ):
        for k in self.kinder or []:
            if k.typ == typ:
                return k
        return None

    def bytes(self):
        if self.kinder is not None:
            inhalt = b"".join(k.bytes() for k in self.kinder)
        else:
            inhalt = self.daten
        return struct.pack(">I4s", 8 + len(inhalt), self.typ) + inhalt


def _lesen(f, start, ende, typ):
    """Box-Baum ab start lesen. Nur Behaelter werden aufgeteilt; "meta"
    bleibt ein Blatt (sein Aufbau ist bei ISO und QuickTime verschieden)."""
    if typ in _BEHAELTER:
        kinder = []
        for t, o, kopf, sz in _boxen(f, start, ende):
            kinder.append(_lesen(f, o + kopf, o + sz, t))
        return _Box(typ, kinder=kinder)
    f.seek(start)
    return _Box(typ, daten=f.read(ende - start))


def _moov_finden(f, dateigroesse):
    for t, o, kopf, sz in _boxen(f, 0, dateigroesse):
        if t == b"moov":
            return o, kopf, sz
    raise Export2GoProFehler("no moov box found - not an MP4 file?")


def quell_kennungen(pfad):
    """GoPro-Kennungen (udta) einer Quell-GoPro lesen: {typ: bytes}.
    Leeres dict, wenn die Datei keine GoPro ist oder nicht lesbar."""
    try:
        groesse = os.path.getsize(pfad)
        with open(pfad, "rb") as f:
            o, kopf, sz = _moov_finden(f, groesse)
            for t, o2, kopf2, sz2 in _boxen(f, o + kopf, o + sz):
                if t != b"udta":
                    continue
                gefunden = {}
                for t3, o3, kopf3, sz3 in _boxen(f, o2 + kopf2, o2 + sz2):
                    if t3 in UDTA_GOPRO:
                        f.seek(o3 + kopf3)
                        gefunden[t3] = f.read(sz3 - kopf3)
                return gefunden if b"FIRM" in gefunden else {}
    except (OSError, Export2GoProFehler, struct.error):
        pass
    return {}


def modell_aus_firmware(firm):
    text = firm.decode("latin1", "replace") if isinstance(firm, bytes) else str(firm)
    for anfang, name in _MODELLE.items():
        if text.startswith(anfang):
            return name
    return VORGABE_MODELL


# ---------------------------------------------------------------------------
# GPMF aus GPX-Punkten
# ---------------------------------------------------------------------------
def _klv(schluessel, typ, groesse, anzahl, nutzdaten):
    kopf = schluessel + bytes([ord(typ) if typ else 0, groesse]) + struct.pack(">H", anzahl)
    return kopf + nutzdaten + b"\0" * ((-len(nutzdaten)) % 4)


def _verschachtelt(schluessel, inhalt):
    # Laengenfeld 16 Bit: bis 64 KB in Bytes, darueber in 4-Byte-Einheiten
    # (der Inhalt besteht aus KLV-Eintraegen und ist immer durch 4 teilbar).
    if len(inhalt) <= 0xFFFF:
        return schluessel + b"\0\x01" + struct.pack(">H", len(inhalt)) + inhalt
    return schluessel + b"\0\x04" + struct.pack(">H", len(inhalt) // 4) + inhalt


def _abstand_m(a, b):
    r = 6371008.8
    la1, lo1, la2, lo2 = map(math.radians, (a[1], a[2], b[1], b[2]))
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 2 * r * math.asin(min(1.0, math.sqrt(h)))


class _Strecke:
    """Lineare Interpolation ueber die GPX-Punkte (Zeit relativ zum Video)."""

    def __init__(self, punkte):
        # punkte: [(rel_s, lat, lon, ele), ...], aufsteigend
        self.p = punkte
        self.t = [p[0] for p in punkte]
        self.v2 = []
        self.v3 = []
        for i in range(len(punkte) - 1):
            a, b = punkte[i], punkte[i + 1]
            dt = max(b[0] - a[0], 1e-3)
            d = _abstand_m(a, b)
            self.v2.append(d / dt)
            self.v3.append(math.hypot(d, b[3] - a[3]) / dt)
        self.v2.append(self.v2[-1] if self.v2 else 0.0)
        self.v3.append(self.v3[-1] if self.v3 else 0.0)

    def bei(self, t):
        t = min(max(t, self.t[0]), self.t[-1])
        i = min(max(bisect.bisect_right(self.t, t) - 1, 0), len(self.t) - 2)
        a, b = self.p[i], self.p[i + 1]
        f = (t - a[0]) / (b[0] - a[0]) if b[0] > a[0] else 0.0
        return (a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f,
                a[3] + (b[3] - a[3]) * f, self.v2[i], self.v3[i])


def gpmf_pakete(punkte, start_utc, video_s, modell=VORGABE_MODELL,
                formate=GPS_FORMATE):
    """GPMF-Pakete (je 1,001 s) mit GPS fuer die ganze Videolaenge.

    punkte:    [(rel_s, lat, lon, ele), ...] - Zeit relativ zum Videoanfang
    start_utc: datetime des Videoanfangs (UTC)
    video_s:   Laenge des Videos in Sekunden
    formate:   welche GPS-Stroeme: "GPS5" und/oder "GPS9" (wie die Kamera)
    Rueckgabe: (liste der Pakete als bytes, liste der Dauern in ms)
    """
    formate = tuple(f for f in GPS_FORMATE if f in formate) or VORGABE_GPS
    if len(punkte) < 2:
        raise Export2GoProFehler("not enough GPX points")
    if start_utc.tzinfo is None:
        start_utc = start_utc.replace(tzinfo=datetime.timezone.utc)
    strecke = _Strecke(sorted(punkte))
    epoche2000 = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
    t0 = (start_utc - epoche2000).total_seconds()
    anzahl = max(1, math.ceil(video_s * 1000 / NS_SAMPLE_MS - 1e-6))
    dvnm = modell.encode("ascii", "replace")
    pakete, dauern = [], []
    tsmp = 0
    for i in range(anzahl):
        st = i * NS_SAMPLE_MS / 1000.0
        g5 = bytearray()
        g9 = bytearray()
        for k in range(HZ):
            t = st + k * NS_SAMPLE_MS / 1000.0 / HZ
            la, lo, al, v2, v3 = strecke.bei(t)
            werte5 = (round(la * 1e7), round(lo * 1e7), round(al * 1000),
                      round(v2 * 1000), round(v3 * 100))
            g5 += struct.pack(">5l", *werte5)
            absolut = t0 + t
            tage = int(absolut // 86400)
            ms = round((absolut - tage * 86400) * 1000)
            g9 += struct.pack(">7l2H", *werte5, tage, ms, GPS_DOP, GPS_FIX)
        u = start_utc + datetime.timedelta(seconds=st)
        gpsu = u.strftime("%y%m%d%H%M%S") + ".%03d" % (u.microsecond // 1000)
        tsmp += HZ
        stmp = _klv(b"STMP", "J", 8, 1, struct.pack(">Q", int(round(st * 1e6))))
        tsmp_klv = _klv(b"TSMP", "L", 4, 1, struct.pack(">L", tsmp))
        name5 = b"GPS (Lat., Long., Alt., 2D speed, 3D speed)"
        name9 = b"GPS (Lat., Long., Alt., 2D, 3D, days, secs, DOP, fix)"
        strm5 = (stmp + tsmp_klv
                 + _klv(b"STNM", "c", len(name5), 1, name5)
                 + _klv(b"GPSF", "L", 4, 1, struct.pack(">L", GPS_FIX))
                 + _klv(b"GPSU", "U", 16, 1, gpsu.encode("ascii"))
                 + _klv(b"GPSP", "S", 2, 1, struct.pack(">H", GPS_DOP))
                 + _klv(b"UNIT", "c", 3, 5, b"degdegm\0\0m/sm/s")
                 + _klv(b"SCAL", "l", 4, 5, struct.pack(
                     ">5l", 10000000, 10000000, 1000, 1000, 100))
                 + _klv(b"GPSA", "F", 4, 1, b"MSLV")
                 + _klv(b"GPS5", "l", 20, HZ, bytes(g5)))
        strm9 = (stmp + tsmp_klv
                 + _klv(b"STNM", "c", len(name9), 1, name9)
                 + _klv(b"UNIT", "c", 3, 9, b"degdegm\0\0m/sm/s\0\0\0s\0\0\0\0\0\0\0\0")
                 + _klv(b"TYPE", "c", 9, 1, b"lllllllSS")
                 + _klv(b"SCAL", "l", 4, 9, struct.pack(
                     ">9l", 10000000, 10000000, 1000, 1000, 100, 1, 1000, 100, 1))
                 + _klv(b"GPSA", "F", 4, 1, b"MSLV")
                 + _klv(b"GPS9", "?", 32, HZ, bytes(g9)))
        geraet = (_klv(b"DVID", "L", 4, 1, struct.pack(">L", 1))
                  + _klv(b"DVNM", "c", len(dvnm), 1, dvnm)
                  + (_verschachtelt(b"STRM", strm5) if "GPS5" in formate else b"")
                  + (_verschachtelt(b"STRM", strm9) if "GPS9" in formate else b""))
        pakete.append(_verschachtelt(b"DEVC", geraet))
        if i < anzahl - 1:
            dauern.append(NS_SAMPLE_MS)
        else:
            dauern.append(max(1, int(round(video_s * 1000)) - NS_SAMPLE_MS * (anzahl - 1)))
    return pakete, dauern


# ---------------------------------------------------------------------------
# Geschwindigkeit (ab 7.08): was ein Faktor aus der Fahrt macht
# ---------------------------------------------------------------------------
FAKTOR_MIN, FAKTOR_MAX = 1.0, 4.0
GLAETTUNG_S = 2          # +-2 s, also ueber 5 s gemittelt


def tempo_werte(punkte, faktor, grenze_kmh):
    """Kennzahlen der Fahrt bei `faktor`-facher Geschwindigkeit.

    punkte: [(rel_s, lat, lon, ele), ...] wie fuer Export2GoPro. Die
    Geschwindigkeit wird ueber 5 s gemittelt, damit einzelne GPS-Ausreisser
    nicht als Spitze erscheinen. Abschnitte ueber der Grenze, die weniger
    als 3 s auseinanderliegen, zaehlen als einer.
    Rueckgabe dict (Zeiten in Ausgabesekunden, Geschwindigkeiten in km/h).
    """
    p = sorted(punkte)
    if len(p) < 2 or p[-1][0] <= p[0][0]:
        return None
    t0, t1 = p[0][0], p[-1][0]
    zeiten = [q[0] for q in p]
    kum = [0.0]
    for a, b in zip(p, p[1:]):
        kum.append(kum[-1] + _abstand_m(a, b))

    def strecke(t):
        t = min(max(t, t0), t1)
        i = min(max(bisect.bisect_right(zeiten, t) - 1, 0), len(p) - 2)
        a, b = zeiten[i], zeiten[i + 1]
        f = (t - a) / (b - a) if b > a else 0.0
        return kum[i] + (kum[i + 1] - kum[i]) * f

    sekunden = int(t1 - t0)
    v = []                                   # m/s je Rohsekunde, geglaettet
    for k in range(sekunden + 1):
        a = max(t0, t0 + k - GLAETTUNG_S)
        b = min(t1, t0 + k + GLAETTUNG_S)
        v.append((strecke(b) - strecke(a)) / (b - a) if b > a else 0.0)
    kmh = [x * 3.6 * faktor for x in v]
    sortiert = sorted(kmh)
    abschnitte, beginn, letzte = [], None, None
    for k, x in enumerate(kmh):
        if x > grenze_kmh:
            if beginn is not None and k - letzte <= 3:
                letzte = k
                continue
            if beginn is not None:
                abschnitte.append((beginn, letzte + 1))
            beginn = letzte = k
    if beginn is not None:
        abschnitte.append((beginn, letzte + 1))
    ueber = sum(1 for x in kmh if x > grenze_kmh)
    laengster = max(abschnitte, key=lambda ab: ab[1] - ab[0]) if abschnitte else None
    return {
        "dauer_roh": t1 - t0,
        "dauer": (t1 - t0) / faktor,
        "schnitt_kmh": kum[-1] / (t1 - t0) * 3.6 * faktor,
        "p95_kmh": sortiert[int(0.95 * (len(sortiert) - 1))],
        "max_kmh": sortiert[-1],
        "abschnitte": len(abschnitte),
        "ueber_s": ueber / faktor,
        "ueber_anteil": ueber / max(1, len(kmh)),
        "laengster": ((laengster[0] / faktor, (laengster[1] - laengster[0]) / faktor)
                      if laengster else None),
    }


# ---------------------------------------------------------------------------
# Bewegungsdaten aus den Original-GoPros (ab 7.08)
# ---------------------------------------------------------------------------
def _klv_liste(b, start, ende):
    """(schluessel, bytes) der KLV-Eintraege zwischen start und ende."""
    o, liste = start, []
    while o + 8 <= ende:
        n = 8 + ((b[o + 5] * struct.unpack(">H", b[o + 6:o + 8])[0] + 3) & ~3)
        liste.append((b[o:o + 4], b[o:o + n]))
        o += n
    return liste


def _ist_gps(strm):
    return any(k in (b"GPS5", b"GPS9") for k, _ in _klv_liste(strm, 8, len(strm)))


def _stmp(strm):
    for k, t in _klv_liste(strm, 8, len(strm)):
        if k == b"STMP" and len(t) >= 16:
            return struct.unpack(">Q", t[8:16])[0]
    return None


class _QuellTelemetrie:
    """Die GPMF-Pakete einer Original-GoPro mit ihren Startzeiten."""

    def __init__(self, pfad, hoechstens=None, je_paket=None):
        """hoechstens: nur so viele Pakete lesen (fuer hat_bewegung).
        je_paket(): vor jedem Paket gerufen; eine Ausnahme daraus bricht das
        Lesen ab (core/stabilitaet)."""
        self._je_paket = je_paket
        self.pakete, self.starts = [], []
        self.modell, self.formate = None, set()
        self._hoechstens = hoechstens
        self._reihen = {}
        groesse = os.path.getsize(pfad)
        with open(pfad, "rb") as f:
            o, k, sz = _moov_finden(f, groesse)
            moov = _lesen(f, o + k, o + sz, b"moov")
            for trak in (x for x in moov.kinder if x.typ == b"trak"):
                mdia = trak.kind(b"mdia")
                if mdia is None or mdia.kind(b"hdlr") is None:
                    continue
                stbl = mdia.kind(b"minf").kind(b"stbl")
                stsd = stbl.kind(b"stsd")
                if mdia.kind(b"hdlr").daten[8:12] != b"meta" or \
                        stsd is None or stsd.daten[12:16] != b"gpmd":
                    continue
                ts = struct.unpack(">I", mdia.kind(b"mdhd").daten[
                    (20 if mdia.kind(b"mdhd").daten[0] == 1 else 12):][:4])[0]
                self._lesen(f, stbl, ts)
                break
        for p in self.pakete:
            for kk, t in _klv_liste(p, 8, len(p)):
                if kk == b"DVNM" and self.modell is None:
                    self.modell = t[8:8 + t[5] * struct.unpack(">H", t[6:8])[0]] \
                        .split(b"\0")[0].decode("latin1", "replace")
                if kk == b"STRM":
                    for k3, _ in _klv_liste(t, 8, len(t)):
                        if k3 in (b"GPS5", b"GPS9"):
                            self.formate.add(k3.decode())
            if self.modell and len(self.formate) == 2:
                break

    def _lesen(self, f, stbl, ts):
        d = stbl.kind(b"stsz").daten
        einheit, n = struct.unpack(">II", d[4:12])
        groessen = ([einheit] * n if einheit else
                    list(struct.unpack(f">{n}I", d[12:12 + 4 * n])))
        co = stbl.kind(b"co64") or stbl.kind(b"stco")
        m = struct.unpack(">I", co.daten[4:8])[0]
        bloecke = (struct.unpack(f">{m}Q", co.daten[8:8 + 8 * m]) if co.typ == b"co64"
                   else struct.unpack(f">{m}I", co.daten[8:8 + 4 * m]))
        d = stbl.kind(b"stsc").daten
        eintraege = [struct.unpack(">III", d[8 + 12 * i:20 + 12 * i])
                     for i in range(struct.unpack(">I", d[4:8])[0])]
        nr = 0
        for i, (erster, je_block, _beschr) in enumerate(eintraege):
            letzter = eintraege[i + 1][0] - 1 if i + 1 < len(eintraege) else m
            for blk in range(erster, letzter + 1):
                pos = bloecke[blk - 1]
                for _ in range(je_block):
                    if nr >= n:
                        break
                    if self._hoechstens and nr >= self._hoechstens:
                        break
                    if self._je_paket:
                        self._je_paket()
                    f.seek(pos)
                    self.pakete.append(f.read(groessen[nr]))
                    pos += groessen[nr]
                    nr += 1
        d = stbl.kind(b"stts").daten
        t = 0
        for i in range(struct.unpack(">I", d[4:8])[0]):
            anzahl, dauer = struct.unpack(">II", d[8 + 8 * i:16 + 8 * i])
            for _ in range(anzahl):
                self.starts.append(t / float(ts))
                t += dauer
        self.ende = t / float(ts)
        self.starts = self.starts[:len(self.pakete)]

    def hat_bewegung(self):
        """True, wenn Gyroskop UND Beschleunigung mit Werten drin sind. Ein
        Export mit 7.07 hat zwar eine Telemetriespur, aber nur mit GPS."""
        if not hasattr(self, "_bewegung"):
            gefunden = set()
            for p in self.pakete[:5]:
                for k, t in _klv_liste(p, 8, len(p)):
                    if k == b"STRM":
                        gefunden |= {k3 for k3, d in _klv_liste(t, 8, len(t))
                                     if k3 in (b"GYRO", b"ACCL") and len(d) > 8}
            self._bewegung = len(gefunden) == 2
        return self._bewegung

    def reihe(self, schluessel):
        """Alle Werte eines Stroms hintereinander: (bytes je Probe, bytes,
        Nummer der ersten Probe je Paket). Bei ACCL und GYRO statt der bytes
        die laufenden Summen je Achse, zum Mitteln."""
        if schluessel in self._reihen:
            return self._reihen[schluessel]
        breite, teile, erste, nr = 0, [], [], 0
        for p in self.pakete:
            erste.append(nr)
            for k, t in _klv_liste(p, 8, len(p)):
                if k != b"STRM":
                    continue
                d = _klv_liste(t, 8, len(t))[-1][1]
                if d[:4] == schluessel:
                    anzahl = struct.unpack(">H", d[6:8])[0]
                    breite = d[5] or breite
                    teile.append(d[8:8 + d[5] * anzahl])
                    nr += anzahl
        erste.append(nr)
        daten = b"".join(teile)
        if schluessel in _MITTELN:
            werte = struct.unpack(f">{len(daten) // 2}h", daten)
            summen = []
            for achse in range(3):
                s, reihe = 0, array.array("q", [0])
                for w in werte[achse::3]:
                    s += w
                    reihe.append(s)
                summen.append(reihe)
            daten = summen
        self._reihen[schluessel] = (breite, daten, erste)
        return self._reihen[schluessel]

    def probe_bei(self, erste, sekunde):
        """Nummer der Probe (mit Bruchteil) zu einer Sekunde der Datei."""
        i = min(max(bisect.bisect_right(self.starts, sekunde) - 1, 0),
                len(self.starts) - 1)
        bis = self.starts[i + 1] if i + 1 < len(self.starts) else self.ende
        f = (sekunde - self.starts[i]) / max(1e-6, bis - self.starts[i])
        return erste[i] + min(max(f, 0.0), 1.0) * (erste[i + 1] - erste[i])

    def paket_bei(self, sekunde):
        if not self.pakete:
            return None
        i = bisect.bisect_right(self.starts, sekunde) - 1
        return self.pakete[min(max(i, 0), len(self.pakete) - 1)]


def quell_telemetrie(pfad, log=_log):
    """_QuellTelemetrie einer Datei, oder None (keine GoPro-Telemetrie)."""
    try:
        t = _QuellTelemetrie(pfad)
    except (OSError, Export2GoProFehler, struct.error, AttributeError) as e:
        log(f"[Export2GoPro] No telemetry readable in "
            f"{os.path.basename(pfad)}: {e}")
        return None
    return t if t.pakete else None


def ohne_bewegungsdaten(pfade):
    """Die Dateien aus pfade, die keine Gyrodaten haben. Ist eine dabei, wird
    der ganze Export aus der GPX berechnet. Liest nur den Dateianfang."""
    fehlt = []
    for pfad in pfade:
        try:
            if _QuellTelemetrie(pfad, hoechstens=5).hat_bewegung():
                continue
        except (OSError, Export2GoProFehler, struct.error, AttributeError,
                IndexError):
            pass
        fehlt.append(pfad)
    return fehlt


def _rohzeit(zuordnung, t):
    """Ausgabezeit -> (dateipfad, sekunde in der Datei) ueber die Zuordnung
    aus dem Render. In einer Blende zaehlt das einblendende Stueck.
    Mit Geschwindigkeit ("faktor") steht Ausgabesekunde t fuer Sekunde
    t * faktor der unbeschleunigten Timeline."""
    t = t * float(zuordnung.get("faktor", 1.0) or 1.0)
    treffer = None
    for roh_von, roh_bis, out_von in zuordnung["stuecke"]:
        if out_von <= t < out_von + (roh_bis - roh_von):
            treffer = roh_von + (t - out_von)
    if treffer is None:
        roh_von, roh_bis, out_von = zuordnung["stuecke"][-1]
        treffer = min(roh_bis, roh_von + max(0.0, t - out_von))
    dateien = zuordnung["dateien"]
    for pfad, von, bis in dateien:
        if von <= treffer < bis:
            return pfad, treffer - von
    pfad, von, _bis = dateien[-1]
    return pfad, treffer - von


def _neu_takten(strm, out_us, basis, zaehler):
    """STMP auf die Ausgabezeit, TSMP als Summe dieses Exports."""
    teile = _klv_liste(strm, 8, len(strm))
    name = next((t for k, t in teile if k == b"STNM"), b"?")
    daten = teile[-1][1] if teile else b""
    anzahl = struct.unpack(">H", daten[6:8])[0] if len(daten) >= 8 else 0
    zaehler[name] = zaehler.get(name, 0) + anzahl
    neu = b""
    for k, t in teile:
        if k == b"STMP" and len(t) >= 16:
            alt = struct.unpack(">Q", t[8:16])[0]
            t = t[:8] + struct.pack(">Q", max(0, out_us + alt - basis))
        elif k == b"TSMP" and len(t) >= 12:
            t = t[:8] + struct.pack(">L", zaehler[name] & 0xFFFFFFFF)
        neu += t
    return _verschachtelt(b"STRM", neu)


# Bei Geschwindigkeit > 1: diese Stroeme werden ueber die Zeit gemittelt ...
_MITTELN = (b"ACCL", b"GYRO")
# ... und bei diesen zaehlt die Probe der passenden Quellzeit. Alle uebrigen
# (Szene, Farben, Gesichter, ...) kommen aus dem Quellpaket der Paketmitte.
_NAECHSTE = (b"CORI", b"IORI", b"GRAV", b"SHUT", b"WBAL", b"WRGB", b"ISOE",
             b"EVTG", b"YAVG", b"UNIF", b"FASC", b"WNDM", b"MWET", b"AALP",
             b"MSKP", b"LSKP", b"CSCM")


def _umrechnen(strm, tel, pfad, zuordnung, out_s, dauer_s, faktor):
    """Einen Strom auf die beschleunigte Zeit umrechnen.

    Jede Probe bekommt den Wert ihrer eigenen Quellzeit. ACCL und GYRO werden
    ueber die Zeit gemittelt, die eine Probe jetzt umfasst; die Drehrate mal
    Faktor, damit die Drehung insgesamt gleich bleibt."""
    teile = _klv_liste(strm, 8, len(strm))
    if not teile:
        return strm
    schluessel, d = teile[-1]
    anzahl = struct.unpack(">H", d[6:8])[0]
    if schluessel not in _MITTELN + _NAECHSTE or not anzahl:
        return strm
    breite, daten, erste = tel.reihe(schluessel)
    gesamt = erste[-1]
    if breite != d[5] or not gesamt:
        return strm
    voll = anzahl
    anzahl = max(1, round(voll * min(1.0, dauer_s * 1000.0 / NS_SAMPLE_MS)))
    schritt = NS_SAMPLE_MS / 1000.0 / voll

    def stelle(t):
        datei, sek = _rohzeit(zuordnung, t)
        # Reicht das Paket in die naechste Datei, bleibt es beim Ende dieser.
        return tel.probe_bei(erste, sek) if datei == pfad else None
    stellen, vorige = [], None
    for k in range(anzahl):
        p = stelle(out_s + k * schritt)
        vorige = p if p is not None else vorige
        stellen.append(vorige)
    fest = next((p for p in stellen if p is not None), 0.0)
    stellen = [fest if p is None else p for p in stellen]
    if schluessel in _MITTELN:
        mal = faktor if schluessel == b"GYRO" else 1.0
        werte = []
        for p in stellen:
            a = min(max(p, 0.0), max(0.0, gesamt - faktor))
            b = min(a + faktor, float(gesamt))
            ia, ib = min(int(a), gesamt - 1), min(int(b), gesamt - 1)
            for s in daten:
                sa = s[ia] + (s[ia + 1] - s[ia]) * (a - ia)
                sb = s[ib] + (s[ib + 1] - s[ib]) * (b - ib)
                w = round((sb - sa) / max(1e-9, b - a) * mal)
                werte.append(max(-32768, min(32767, w)))
        neu = struct.pack(f">{len(werte)}h", *werte)
    else:
        neu = b"".join(daten[i * breite:(i + 1) * breite] for i in (
            min(max(int(p + 0.5), 0), gesamt - 1) for p in stellen))
    inhalt = b"".join(t for _k, t in teile[:-1])
    return _verschachtelt(b"STRM", inhalt + _klv(
        schluessel, chr(d[4]), breite, anzahl, neu))


# Koepfe der berechneten Stroeme, wie eine MISSION 1 sie schreibt (HERO10 ist
# gleich); Temperatur 45,8 Grad wie gemessen.
_IMU_KOPF = (_klv(b"ORIN", "c", 3, 1, b"ZXY"),
             _klv(b"TMPC", "f", 4, 1, struct.pack(">f", 45.8)))
_GPX_STROEME = {
    b"ACCL": (b"Accelerometer", b"m/s\xb2", gpx_bewegung.SKALA_ACCL),
    b"GYRO": (b"Gyroscope", b"rad/s", gpx_bewegung.SKALA_GYRO),
    b"CORI": (b"CameraOrientation", None, gpx_bewegung.SKALA_Q),
    b"IORI": (b"ImageOrientation", None, gpx_bewegung.SKALA_Q),
    b"GRAV": (b"Gravity Vector", None, gpx_bewegung.SKALA_Q),
}


def _gpx_stroeme(bewegung, i, out_us, dauer_s, zaehler):
    """Die berechneten Stroeme eines Ausgabepakets als STRM-Bloecke."""
    aus = b""
    for schluessel, breite, anzahl, daten in bewegung.paket(i, dauer_s):
        name, einheit, skala = _GPX_STROEME[schluessel]
        zaehler[name] = zaehler.get(name, 0) + anzahl
        aus += _verschachtelt(b"STRM", (
            _klv(b"STMP", "J", 8, 1, struct.pack(">Q", out_us))
            + _klv(b"TSMP", "L", 4, 1, struct.pack(">L", zaehler[name]))
            + _klv(b"STNM", "c", len(name), 1, name)
            + ((_IMU_KOPF[0] + _klv(b"SIUN", "c", len(einheit), 1, einheit))
               if einheit else b"")
            + _klv(b"SCAL", "s", 2, 1, struct.pack(">h", skala))
            + (_IMU_KOPF[1] if einheit else b"")
            + _klv(schluessel, "s", 2 * breite, anzahl, daten)))
    return aus


def pakete_mit_bewegung(gps_pakete, zuordnung, telemetrien, log=_log,
                        bewegung=None, dauern=None):
    """Je Ausgabepaket: die Stroeme des passenden Quellpakets (ohne dessen
    GPS) mit neuen Zeitstempeln, dazu das GPS aus gps_pakete an der Stelle,
    an der die Kamera ihr GPS schreibt. Mit bewegung (gpx_bewegung.
    GpxBewegung) kommen die Bewegungsdaten aller Pakete aus der GPX.
    telemetrien: {pfad: _QuellTelemetrie oder None}."""
    neu, aus_quelle, aus_gpx, zaehler = [], 0, 0, {}
    faktor = float(zuordnung.get("faktor", 1.0) or 1.0)
    for i, gps in enumerate(gps_pakete):
        out_s = i * NS_SAMPLE_MS / 1000.0
        pfad, sek = _rohzeit(zuordnung, out_s + NS_SAMPLE_MS / 2000.0)
        tel = telemetrien.get(pfad)
        dauer_s = (dauern[i] if dauern else NS_SAMPLE_MS) / 1000.0
        out_us = int(round(out_s * 1e6))
        if bewegung is not None:
            teile = _klv_liste(gps, 8, len(gps))
            neu.append(_verschachtelt(b"DEVC", (
                b"".join(t for k, t in teile if k != b"STRM")
                + _gpx_stroeme(bewegung, i, out_us, dauer_s, zaehler)
                + b"".join(t for k, t in teile if k == b"STRM"))))
            aus_gpx += 1
            continue
        quelle = tel.paket_bei(sek) if tel else None
        if quelle is None:
            neu.append(gps)
            continue
        gps_strms = [t for k, t in _klv_liste(gps, 8, len(gps)) if k == b"STRM"]
        teile = _klv_liste(quelle, 8, len(quelle))
        zeiten = [s for s in (_stmp(t) for k, t in teile if k == b"STRM")
                  if s is not None]
        basis = min(zeiten) if zeiten else 0
        inhalt, gps_drin = b"", False
        for k, t in teile:
            if k != b"STRM":
                inhalt += t
            elif _ist_gps(t):
                if not gps_drin:
                    inhalt += b"".join(gps_strms)
                    gps_drin = True
            else:
                if faktor > 1.0:
                    t = _umrechnen(t, tel, pfad, zuordnung, out_s, dauer_s,
                                   faktor)
                inhalt += _neu_takten(t, out_us, basis, zaehler)
        if not gps_drin:
            inhalt += b"".join(gps_strms)
        neu.append(_verschachtelt(b"DEVC", inhalt))
        aus_quelle += 1
    if aus_quelle:
        log(f"[Export2GoPro] Gyro/motion data: taken from the metadata of the "
            f"source files in {aus_quelle} of {len(neu)} packets"
            + (f", converted to speed x{faktor:.2f}" if faktor > 1.0 else ""))
    if aus_gpx:
        log(f"[Export2GoPro] Gyro/motion data: CALCULATED FROM THE GPX in "
            f"{aus_gpx} of {len(neu)} packets, not taken from metadata")
    return neu


# ---------------------------------------------------------------------------
# Die Telemetriespur
# ---------------------------------------------------------------------------
_MATRIX = struct.pack(">9l", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def _voll(typ, version, flags, inhalt):
    return _Box(typ, daten=struct.pack(">I", (version << 24) | flags) + inhalt)


def _telemetrie_trak(spur_id, film_dauer, film_ts, groessen, dauern, offset):
    """trak "GoPro MET" wie in der angenommenen Vorbild-Datei."""
    jetzt = 0  # Zeitstempel 0 = unbekannt; die Spur erbt nichts davon
    md_dauer = sum(dauern)
    tkhd = _voll(b"tkhd", 1, 7, struct.pack(
        ">QQI4xQ8xhhh2x", jetzt, jetzt, spur_id, film_dauer, 0, 0, 0)
        + _MATRIX + struct.pack(">II", 0, 0))
    mdhd = _voll(b"mdhd", 1, 0, struct.pack(
        ">QQIQH2x", jetzt, jetzt, 1000, md_dauer, 0x55C4))
    hdlr = _voll(b"hdlr", 0, 0, struct.pack(">I4s12x", 0, b"meta")
                 + b"GoPro MET\0")
    nmhd = _voll(b"nmhd", 0, 0, b"")
    dref = _voll(b"dref", 0, 0, struct.pack(">I", 1)
                 + _voll(b"url ", 0, 1, b"").bytes())
    dinf = _Box(b"dinf", kinder=[dref])
    # Probeneintrag "gpmd": 6 Bytes reserviert, Datenreferenz 1, dazu btrt.
    groesste = max(groessen)
    mittel = int(sum(groessen) * 8 * 1000 / max(1, md_dauer))
    btrt = _Box(b"btrt", daten=struct.pack(">III", groesste, mittel, mittel))
    gpmd = _Box(b"gpmd", daten=b"\0" * 6 + struct.pack(">H", 1) + btrt.bytes())
    stsd = _voll(b"stsd", 0, 0, struct.pack(">I", 1) + gpmd.bytes())
    # stts: gleiche Dauern zusammenfassen
    laeufe = []
    for d in dauern:
        if laeufe and laeufe[-1][1] == d:
            laeufe[-1][0] += 1
        else:
            laeufe.append([1, d])
    stts = _voll(b"stts", 0, 0, struct.pack(">I", len(laeufe))
                 + b"".join(struct.pack(">II", n, d) for n, d in laeufe))
    # Alle Pakete liegen hintereinander in EINEM Block.
    stsc = _voll(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, len(groessen), 1))
    stsz = _voll(b"stsz", 0, 0, struct.pack(">II", 0, len(groessen))
                 + b"".join(struct.pack(">I", g) for g in groessen))
    co64 = _voll(b"co64", 0, 0, struct.pack(">IQ", 1, offset))
    stbl = _Box(b"stbl", kinder=[stsd, stts, stsc, stsz, co64])
    minf = _Box(b"minf", kinder=[nmhd, dinf, stbl])
    mdia = _Box(b"mdia", kinder=[mdhd, hdlr, minf])
    return _Box(b"trak", kinder=[tkhd, mdia])


def _codec(mdia):
    """Format des ersten Probeneintrags (stsd), z. B. b"hvc1"."""
    try:
        stsd = mdia.kind(b"minf").kind(b"stbl").kind(b"stsd")
        return stsd.daten[12:16]
    except AttributeError:
        return b""


def _hdlr_umbenennen(trak):
    """Spurnamen wie bei der GoPro ("GoPro H.265"/"GoPro AVC", "GoPro AAC")."""
    mdia = trak.kind(b"mdia")
    hdlr = mdia.kind(b"hdlr") if mdia else None
    if hdlr is None or len(hdlr.daten) < 24:
        return
    art = hdlr.daten[8:12]
    if art == b"vide":
        name = _VIDEONAMEN.get(_codec(mdia))
    elif art == b"soun":
        name = _TONNAME
    else:
        name = None
    if name:
        hdlr.daten = hdlr.daten[:24] + name + b"\0"


def _mvhd_werte(mvhd):
    d = mvhd.daten
    if d[0] == 1:
        ts, dauer = struct.unpack(">IQ", d[20:32])
        naechste_pos = 4 + 8 + 8 + 4 + 8 + 4 + 2 + 10 + 36 + 24
    else:
        ts, dauer = struct.unpack(">II", d[12:20])
        naechste_pos = 4 + 4 + 4 + 4 + 4 + 4 + 2 + 10 + 36 + 24
    naechste = struct.unpack(">I", d[naechste_pos:naechste_pos + 4])[0]
    return ts, dauer, naechste, naechste_pos


def einbauen(mp4_pfad, punkte, start_utc, kennungen=None, log=_log,
             zuordnung=None, pakete=None, nur_gpx=False):
    """Telemetrie und GoPro-Kennungen in mp4_pfad einbauen (an Ort und Stelle).

    punkte:    [(rel_s, lat, lon, ele), ...], Zeit relativ zum Videoanfang
    start_utc: datetime des Videoanfangs
    kennungen: {typ: bytes} aus quell_kennungen(), sonst Vorgaben
    zuordnung: {"stuecke": [[roh_von, roh_bis, out_von], ...],
                "dateien": [[pfad, von, bis], ...]} (Sekunden) aus dem
               Render - dann kommen die Bewegungsdaten aus den Quellen
    pakete:    fertige (pakete, dauern) - fuer die LRV, die dieselbe
               Telemetrie bekommt wie die grosse Datei
    nur_gpx:   Gyrodaten immer aus der GPX berechnen, auch wenn die Quelle
               welche hat (Haken im Exportfenster)
    Rueckgabe: (pakete, dauern)
    """
    kennungen = dict(kennungen or {})
    if b"FIRM" not in kennungen:
        kennungen = {b"FIRM": VORGABE_FIRM}
        log("[Export2GoPro] Source is no GoPro file - using default "
            f"identity {VORGABE_MODELL} ({VORGABE_FIRM.decode()})")
    modell = modell_aus_firmware(kennungen[b"FIRM"])

    groesse = os.path.getsize(mp4_pfad)
    with open(mp4_pfad, "r+b") as f:
        moov_o, moov_kopf, moov_sz = _moov_finden(f, groesse)
        moov = _lesen(f, moov_o + moov_kopf, moov_o + moov_sz, b"moov")

        mvhd = moov.kind(b"mvhd")
        if mvhd is None:
            raise Export2GoProFehler("no mvhd box")
        film_ts, film_dauer, naechste_id, naechste_pos = _mvhd_werte(mvhd)
        video_s = film_dauer / float(film_ts)

        spuren = [k for k in moov.kinder if k.typ == b"trak"]
        for k in spuren:
            mdia = k.kind(b"mdia")
            h = mdia.kind(b"hdlr") if mdia else None
            if h is not None and h.daten[8:12] == b"meta":
                raise Export2GoProFehler(
                    "file already has a metadata track (telemetry?)")
        for k in spuren:
            _hdlr_umbenennen(k)

        if pakete is None:
            pakete, dauern = _pakete_bauen(punkte, start_utc, video_s, modell,
                                           zuordnung, log, nur_gpx)
        else:
            pakete, dauern = pakete
        daten = b"".join(pakete)

        # 1) mdat mit den Paketen ans Ende
        f.seek(0, os.SEEK_END)
        ende = f.tell()
        mdat_kopf = struct.pack(">I4s", 8 + len(daten), b"mdat")
        f.write(mdat_kopf)
        f.write(daten)
        daten_offset = ende + len(mdat_kopf)

        # 2) neues moov: Telemetriespur + Kennungen
        trak = _telemetrie_trak(naechste_id, film_dauer, film_ts,
                                [len(p) for p in pakete], dauern, daten_offset)
        mvhd.daten = (mvhd.daten[:naechste_pos]
                      + struct.pack(">I", naechste_id + 1)
                      + mvhd.daten[naechste_pos + 4:])
        letzte_trak = max(i for i, k in enumerate(moov.kinder) if k.typ == b"trak")
        moov.kinder.insert(letzte_trak + 1, trak)
        udta = moov.kind(b"udta")
        if udta is None:
            udta = _Box(b"udta", kinder=[])
            moov.kinder.append(udta)
        udta.kinder = [k for k in udta.kinder if k.typ not in UDTA_GOPRO]
        for typ in UDTA_GOPRO:
            if typ in kennungen:
                udta.kinder.append(_Box(typ, daten=kennungen[typ]))
        f.write(moov.bytes())
        f.flush()
        os.fsync(f.fileno())

        # 3) altes moov stilllegen: nur der Typ wird zu "free"
        f.seek(moov_o + 4)
        f.write(b"free")
        f.flush()
        os.fsync(f.fileno())
    log(f"[Export2GoPro] Telemetry track 'GoPro MET' and GoPro identity "
        f"(FIRM {kennungen[b'FIRM'].decode('latin1')}) added to "
        f"{os.path.basename(mp4_pfad)}")
    return pakete, dauern


def _pakete_bauen(punkte, start_utc, video_s, modell, zuordnung, log,
                  nur_gpx=False):
    """GPS aus der GPX, im Format der Quellkamera; mit Zuordnung dazu die
    Bewegungsdaten aus den Quellen."""
    telemetrien = {}
    if zuordnung:
        for pfad, _von, _bis in zuordnung.get("dateien", []):
            if pfad not in telemetrien:
                telemetrien[pfad] = quell_telemetrie(pfad, log)
    erste = next((t for t in telemetrien.values() if t), None)
    if erste:
        modell = erste.modell or modell
    # GPS-Format wie die Quelle; hat sie kein GPS (z.B. GPS aus), nach dem
    # Kameranamen: bis HERO10 nur GPS5, HERO11/12 beide, die neuen nur GPS9.
    formate = tuple(sorted(erste.formate)) if erste else ()
    if not formate:
        if modell.startswith(("HERO13", "MISSION", "MAX")):
            formate = VORGABE_GPS
        elif modell.startswith(("HERO11", "HERO12")):
            formate = GPS_FORMATE
        else:
            formate = ("GPS5",)
    pakete, dauern = gpmf_pakete(punkte, start_utc, video_s, modell, formate)
    log(f"[Export2GoPro] {len(pakete)} GPMF packets ({modell}, "
        f"{'+'.join(formate)} {HZ} Hz) for {video_s:.3f} s video")
    if not zuordnung:
        log("[Export2GoPro] GPS only, without motion data (stabilization "
            "cannot be rated)")
        return pakete, dauern
    bewegung = None
    fehlt = [p for p, t in telemetrien.items() if not (t and t.hat_bewegung())]
    if fehlt or nur_gpx:
        if fehlt:
            log("[Export2GoPro] No gyro metadata in "
                + ", ".join(os.path.basename(p) for p in fehlt)
                + " - calculating the gyro data of the whole export from "
                "the GPX ...")
        else:
            log("[Export2GoPro] Chosen: gyro from the GPX instead of the "
                "metadata - calculating ...")
        faktor = float(zuordnung.get("faktor", 1.0) or 1.0)
        bewegung = gpx_bewegung.GpxBewegung(
            punkte, video_s, [s[2] / faktor for s in zuordnung["stuecke"][1:]],
            faktor)
    pakete = pakete_mit_bewegung(pakete, zuordnung, telemetrien, log,
                                 bewegung, dauern)
    return pakete, dauern
