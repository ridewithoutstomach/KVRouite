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
noetig. Die GPMF-Pakete sind wie bei einer HERO11 aufgebaut: je 1,001 s ein
DEVC mit einem GPS5- und einem GPS9-Strom zu je 10 Messungen.

Wie eingebaut wird - ohne MP4Box/ffmpeg, auf Linux, Windows und macOS gleich:
  1. Die GPMF-Pakete werden als eigene "mdat"-Box ans Dateiende gehaengt.
  2. Dahinter kommt ein neues "moov": das alte plus die Telemetriespur, die
     GoPro-Kennungen und die GoPro-Namen der Spuren.
  3. Erst zum Schluss wird das alte "moov" zu "free" umbenannt (4 Bytes).
Das Video selbst wird weder kopiert noch neu kodiert - das dauert Sekunden,
auch bei 11 GB. Bis Schritt 3 gilt das alte moov (es steht vor dem neuen),
danach das neue; die Datei ist also zu jedem Zeitpunkt abspielbar.
"""

import bisect
import datetime
import math
import os
import struct

NS_SAMPLE_MS = 1001        # Dauer eines GPMF-Pakets in ms (wie die GoPro)
HZ = 10                    # GPS-Messungen je Paket
GPS_DOP = 150              # 1.50 - "gut", wie eine GoPro mit freier Sicht
GPS_FIX = 3                # 3D-Fix

# Firmware-Kennung -> Kameraname (DVNM im GPMF). Unbekannt: HERO11.
_MODELLE = {
    "HD9.": "HERO9 Black",
    "H21.": "HERO10 Black",
    "H22.": "HERO11 Black",
    "H23.": "HERO12 Black",
    "H24.": "HERO13 Black",
}
VORGABE_FIRM = b"H22.01.02.32.00"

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


# ---------------------------------------------------------------------------
# LRV: das kleine Vorschauvideo der GoPro
# ---------------------------------------------------------------------------
# Aufbau einer HERO11-LRV (GL010087.LRV): H.264 High, 768x432, ~3 Mbit/s,
# GOP 10 Bilder, dazu dieselbe Telemetrie und dieselben Kennungen wie die
# grosse Datei. Eine so gebaute LRV ohne Ton wurde angenommen.
LRV_BREITE, LRV_HOEHE, LRV_KBPS = 768, 432, 3000


def lrv_erzeugen(quelle, ziel, log=print, abbruch=None, pumpen=None):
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
    return "HERO11 Black"


# ---------------------------------------------------------------------------
# GPMF aus GPX-Punkten
# ---------------------------------------------------------------------------
def _klv(schluessel, typ, groesse, anzahl, nutzdaten):
    kopf = schluessel + bytes([ord(typ) if typ else 0, groesse]) + struct.pack(">H", anzahl)
    return kopf + nutzdaten + b"\0" * ((-len(nutzdaten)) % 4)


def _verschachtelt(schluessel, inhalt):
    return schluessel + b"\0\x01" + struct.pack(">H", len(inhalt)) + inhalt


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


def gpmf_pakete(punkte, start_utc, video_s, modell="HERO11 Black"):
    """GPMF-Pakete (je 1,001 s) fuer die ganze Videolaenge.

    punkte:    [(rel_s, lat, lon, ele), ...] - Zeit relativ zum Videoanfang
    start_utc: datetime des Videoanfangs (UTC)
    video_s:   Laenge des Videos in Sekunden
    Rueckgabe: (liste der Pakete als bytes, liste der Dauern in ms)
    """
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
                  + _verschachtelt(b"STRM", strm5)
                  + _verschachtelt(b"STRM", strm9))
        pakete.append(_verschachtelt(b"DEVC", geraet))
        if i < anzahl - 1:
            dauern.append(NS_SAMPLE_MS)
        else:
            dauern.append(max(1, int(round(video_s * 1000)) - NS_SAMPLE_MS * (anzahl - 1)))
    return pakete, dauern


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


def einbauen(mp4_pfad, punkte, start_utc, kennungen=None, log=print):
    """Telemetrie und GoPro-Kennungen in mp4_pfad einbauen (an Ort und Stelle).

    punkte:    [(rel_s, lat, lon, ele), ...], Zeit relativ zum Videoanfang
    start_utc: datetime des Videoanfangs
    kennungen: {typ: bytes} aus quell_kennungen(), sonst Vorgaben
    """
    kennungen = dict(kennungen or {})
    if b"FIRM" not in kennungen:
        kennungen = {b"FIRM": VORGABE_FIRM}
        log("[Export2GoPro] Source is no GoPro file - using default "
            f"identity {VORGABE_FIRM.decode()}")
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

        pakete, dauern = gpmf_pakete(punkte, start_utc, video_s, modell)
        daten = b"".join(pakete)
        log(f"[Export2GoPro] {len(pakete)} GPMF packets ({modell}, GPS5+GPS9 "
            f"{HZ} Hz) for {video_s:.3f} s video")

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
        f"(FIRM {kennungen[b'FIRM'].decode('latin1')}) added")
    return len(pakete)
