# -*- coding: utf-8 -*-
"""Zweiter Export-Weg: rendern mit GStreamer Editing Services statt ffmpeg.

Diese Datei ist eine ALTERNATIVE zu managers/encoder_manager.py, kein Ersatz.
Beide Wege lesen dieselbe JSON-Konfiguration und schreiben dieselbe Zieldatei,
damit sich die Ergebnisse direkt vergleichen lassen: Laenge, Bildanzahl,
Bildinhalt an gleichen Zeitpunkten, Dauer des Laufs.

    ffmpeg-Weg:  managers.encoder_manager.xfade_main(cfg_path)
    GES-Weg:     managers.ges_encoder_manager.ges_xfade_main(cfg_path)

WER RUFT AUF
------------
managers/encoder_manager.py, EncoderDialog.run_encoding() - das ist der
Export im Encode-Mode. Der Copy-Mode geht einen eigenen Weg ueber ffmpeg
(mainwindow.on_render_clicked) und beruehrt diese Datei nicht.

WARUM ER ANDERS RECHNET
-----------------------
Der ffmpeg-Weg arbeitet in Teilstuecken: erst alle Quellen vorschneiden, dann
in einem Durchlauf komplett neu kodieren (merged.mp4), dann an Keyframes
Teilstuecke herauskopieren, die Blenden einzeln neu kodieren und am Ende alles
mit "-c copy" zusammensetzen. Die Blendenbereiche gehen dabei zweimal durch
einen Encoder.

Der GES-Weg baut dieselbe Schnittfolge als Timeline und kodiert sie in einem
einzigen Durchlauf. Damit entfallen: merged.mp4 als Zwischendatei, das Suchen
und Erzwingen von Keyframes, das Ausrichten der Schnitte auf Keyframes, der
concat-Demuxer samt Laengenmessung - und die Blenden sind erste Generation.

Die Schnittsemantik ist absichtlich identisch:
  * [start, end, -2] -> Anfang wegschneiden
  * [start, end, -1] -> Ende wegschneiden
  * [start, end,  0] -> harte Kante
  * [start, end,  D] -> Blende ueber D Sekunden, MITTIG auf der Kante:
                        D/2 aus dem Material vor der Kante, D/2 aus dem
                        Material hinter der Kante. Die Gesamtlaenge aendert
                        sich dadurch nicht.

TON
---
Bis 6.14 wurde kein Ton ausgegeben (das Profil hiess woertlich "MP4 without
audio", wie beim ffmpeg-Weg mit "-an"). Seit 7.0 bekommt das Profil ein
Audioprofil (AAC), wenn die Konfiguration "audio" auf wahr hat - der Schalter
dazu steht im Encoder Setup auf der Seite "Audio". Die Blenden gelten dann
auch fuer den Ton: die einblendende Haelfte kommt von 0 auf volle Lautstaerke,
die ausblendende geht gleichzeitig auf 0 (_volume_rampe). Anders als beim
Bild reicht EINE Rampe nicht - die obere Ebene deckt das Bild ab, der Ton
beider Ebenen wird vom audiomixer ADDIERT.

Gemessen am 10.09.2026 mit GES-Testclips (GStreamer 1.28.6): voaacenc und
mfaacenc stehen im Bundle mit Rank 128, avenc_aac mit Rank 0; eine lineare
Lautstaerkerampe von 1 auf 0 ueber 2 s ergab RMS 22152 / 11737 / 1459 am
Anfang, in der Mitte und am Ende.

Alle Lautstaerkekurven eines Clips - Blendenrampen, Daempfung des Verkehrs
(core/verkehr, Konfiguration "traffic"/"traffic_db"), Naht eines
Fuellstuecks - werden in _Tonclip gesammelt und als EIN Produkt angewendet.
"""

import json
import math
import os
import tempfile
import time

from PySide6.QtCore import QSettings

# view360 faengt einen fehlenden GStreamer selbst ab und bleibt importierbar -
# wer den ffmpeg-Weg benutzt, merkt davon nichts.
from core import stimme
from core import verkehr
from core import view360
from core import blickverlauf
from core.hardware_detect import GST_HW_ENCODER


class GesRenderError(RuntimeError):
    pass


class GesRenderAbgebrochen(GesRenderError):
    """Der Nutzer hat den Export abgebrochen - kein Fehler, aber kein Ergebnis."""
    pass


# ---------------------------------------------------------------------------
# GStreamer wird bewusst erst beim Aufruf geladen. Wer den ffmpeg-Weg benutzt,
# soll ohne installiertes GStreamer weiterarbeiten koennen.
# ---------------------------------------------------------------------------

Gst = GES = GLib = GstPbutils = GstController = GstVideo = None
NS = 1_000_000_000

# Zuordnung Ausgabezeit -> Rohzeit/Datei des letzten Timeline-Aufbaus,
# gesetzt in _timeline_bauen(); gelesen von Export2GoPro (encoder_manager).
LETZTE_ZUORDNUNG = None


def _lade_gst():
    global Gst, GES, GLib, GstPbutils, GstController, GstVideo
    if Gst is not None:
        return
    import gi
    gi.require_version("Gst", "1.0")
    gi.require_version("GES", "1.0")
    gi.require_version("GstPbutils", "1.0")
    gi.require_version("GstController", "1.0")
    gi.require_version("GstVideo", "1.0")
    from gi.repository import (Gst as _Gst, GES as _GES, GLib as _GLib,
                               GstPbutils as _Pb, GstController as _Ctrl,
                               GstVideo as _Video)
    Gst, GES, GLib = _Gst, _GES, _GLib
    GstPbutils, GstController, GstVideo = _Pb, _Ctrl, _Video
    if not Gst.is_initialized():
        Gst.init(None)
    GES.init()


# ---------------------------------------------------------------------------
# Encoder-Zuordnung: ffmpeg-Name -> GStreamer-Element
# ---------------------------------------------------------------------------
# Die Namen links sind die, die in der JSON stehen ("encoder" bzw.
# "hardware_encode"). Rechts das GStreamer-Element und die Caps, die im
# Encoding-Profil verlangt werden.

_H264 = "video/x-h264"
_H265 = "video/x-h265"

_CPU_ENCODER = {
    "libx264": ("x264enc", _H264),
    "libx265": ("x265enc", _H265),
}

# Die Tabelle der GPU-Encoder steht in core/hardware_detect.py und wird von
# dort geholt. Bis zum 03.09.2026 lag hier eine zweite, wortgleiche Kopie -
# genau die Sorte Doppelung, bei der die beiden Seiten irgendwann
# auseinanderlaufen und die Erkennung etwas anderes prueft als der Export.
_HW_ENCODER = GST_HW_ENCODER

# Tonspur: AAC in MP4. Die Kandidaten in der Reihenfolge, in der sie
# genommen werden - der erste, der im laufenden GStreamer vorhanden ist.
#
#   fdkaacenc  gstreamer1.0-plugins-bad, wo die Distribution ihn baut - die
#              beste Qualitaet, im Windows-Bundle aber nicht vorhanden.
#   avenc_aac  gstreamer1.0-libav, also ueberall, wo die Vorschau laeuft.
#              Rank 0 - encodebin nimmt ihn erst nach _anmelden(). Bevorzugt
#              seit dem 11.09.2026: voaacenc wuergt bei Windgeraeusch das
#              Band um 6-7 kHz ab und laesst es stossweise durch - ein
#              deutlich hoerbares Kreischen (Bernds Rhodes-Aufnahme). Gemessen
#              und im Ohr bestaetigt: avenc_aac gibt dieselbe Bitrate 128k
#              sauber wieder (6-7-kHz-Band deckungsgleich mit der Quelle,
#              voaacenc 30 dB tiefer mit starker Schwankung).
#   voaacenc   im Windows-/macOS-Bundle (gstreamer_plugins_restricted),
#              unter Linux in gstreamer1.0-plugins-bad. Rank 128, "bitrate"
#              in bit/s. Nur noch Rueckfall, wenn avenc_aac fehlt.
#   mfaacenc   Windows Media Foundation; nur als letzter Ausweg, sein
#              "bitrate" kennt nur feste Stufen.
_AAC_ENCODER = ("fdkaacenc", "avenc_aac", "voaacenc", "mfaacenc")
_AAC = "audio/mpeg,mpegversion=4"

# x264/x265 kennen dieselben Namen wie auf der ffmpeg-Kommandozeile.
_SPEED_PRESET = ("ultrafast", "superfast", "veryfast", "faster", "fast",
                 "medium", "slow", "slower", "veryslow", "placebo")


def _element_da(name):
    try:
        return Gst.ElementFactory.make(name, None) is not None
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Zeitachse
# ---------------------------------------------------------------------------

def _keep_segmente(skip_list, gesamt):
    """Bereiche, die BLEIBEN, nachdem Anfangs- und End-Trim entfernt sind.

    Gleiche Regel wie compute_keep_segments() im ffmpeg-Weg: nur die Eintraege
    mit -2 (Anfang) und -1 (Ende) schneiden Material weg; alle anderen Schnitte
    werden spaeter innerhalb der Timeline behandelt.
    """
    trims = sorted((s, e) for s, e, modus in skip_list
                   if modus in (-2, -1) and e > s)
    keeps = []
    lauf = 0.0
    for s, e in trims:
        if s > lauf:
            keeps.append([lauf, s])
        lauf = max(lauf, e)
    if lauf < gesamt:
        keeps.append([lauf, gesamt])
    return keeps


class _Quellen:
    """Die Videoliste als eine durchgehende Rohzeitachse.

    Genau dieselbe Sicht, die auch die Vorschau und der ffmpeg-Weg benutzen:
    die Dateien liegen hintereinander, Zeiten in der Konfiguration beziehen
    sich auf diese gedachte Gesamtdatei.
    """

    def __init__(self, videos):
        self.assets = []
        self.pfade = list(videos)   # fuer die Standbilder des Merge-Fade
        self.grenzen = []      # (start_ns, ende_ns) je Datei
        lauf = 0
        for pfad in videos:
            uri = GLib.filename_to_uri(os.path.abspath(pfad), None)
            asset = GES.UriClipAsset.request_sync(uri)
            dauer = asset.get_duration()
            if not dauer or dauer <= 0:
                raise GesRenderError(f"Duration not readable: {pfad}")
            self.assets.append(asset)
            self.grenzen.append((lauf, lauf + dauer))
            lauf += dauer
        self.gesamt_ns = lauf
        # Ersatz-Tonspuren (Voice Remover, core/stimme): Kennung des
        # Quell-Assets -> Asset der WAV ohne Stimme. Leer, wenn aus.
        self._ton_ersatz = {}

    def ton_ersetzen(self, ersatz):
        """WAV-Dateien als Ersatz fuer den Ton der Quellen anmelden.

        ersatz: {Quellpfad: [(von_s, bis_s, WAV-Pfad), ...]} - je Bereich der
        Datei eine WAV, die bei von_s beginnt (core/stimme.entfernen). Steht
        dieselbe Datei zweimal in der Videoliste, liefert GES beidemal
        dasselbe Asset; die Zuordnung ueber seine Kennung (die URI) trifft
        deshalb beide.
        """
        for pfad, asset in zip(self.pfade, self.assets):
            liste = ersatz.get(pfad) or []
            eintraege = []
            for von_s, bis_s, wav in liste:
                uri = GLib.filename_to_uri(os.path.abspath(wav), None)
                ton = GES.UriClipAsset.request_sync(uri)
                if not ton.get_duration():
                    raise GesRenderError(f"Replacement audio not readable: {wav}")
                eintraege.append((int(round(von_s * NS)), int(round(bis_s * NS)),
                                  wav, ton))
            if eintraege:
                self._ton_ersatz[asset.get_id()] = eintraege

    def tonersatz_liste(self, asset):
        """[(von_ns, bis_ns, wav_pfad, wav_asset)] fuer diese Quelle, oder []."""
        return self._ton_ersatz.get(asset.get_id(), [])

    def ton_fuer(self, asset, inpoint_ns, dauer_ns):
        """Der Ersatz fuer den Ton eines Stuecks: (wav_asset, inpoint in der
        WAV, wav_pfad), oder None wenn kein Bereich das Stueck abdeckt.

        Ein Rahmen Toleranz an den Kanten: die Bereiche wurden auf
        Millisekunden gerundet, die Stuecke liegen auf dem Bildraster.
        """
        toleranz = NS // 10
        for von_ns, bis_ns, wav, ton in self.tonersatz_liste(asset):
            if von_ns - toleranz <= inpoint_ns and inpoint_ns + dauer_ns <= bis_ns + toleranz:
                return ton, max(0, inpoint_ns - von_ns), wav
        return None

    def masse(self):
        """Breite, Hoehe und Bildrate der ersten Datei."""
        info = self.assets[0].get_info()
        stroeme = info.get_video_streams()
        if not stroeme:
            raise GesRenderError("The first file has no video track")
        s = stroeme[0]
        num = s.get_framerate_num() or 30
        den = s.get_framerate_denom() or 1
        return s.get_width(), s.get_height(), num, den

    def tonrate(self):
        """Abtastrate der ersten Datei mit Tonspur, in Hz; 48000 wenn keine.

        GES legt seine Tonspur ab Werk auf 44100 Hz fest (Restriktion der
        AudioTrack: S32LE, 2 Kanaele, 44100). Ohne diese Abfrage wird jede
        GoPro-Aufnahme (48000 Hz) beim Export umgerechnet - so am 10.09.2026
        an einem Export gesehen: Quelle 48000, Ergebnis 44100.
        """
        for asset in self.assets:
            try:
                stroeme = asset.get_info().get_audio_streams()
            except Exception:
                continue
            if stroeme:
                rate = stroeme[0].get_sample_rate()
                if rate and rate > 0:
                    return int(rate)
        return 48000

    def ohne_ton(self):
        """Pfade der Quellen, die keine Tonspur haben.

        GES legt fuer so einen Clip kein Audio-Element an; auf der Tonspur
        der Ausgabe ist dort Stille. Das ist kein Fehler, soll aber im
        Protokoll stehen - sonst sucht jemand die Ursache im Encoder.
        """
        ergebnis = []
        for pfad, asset in zip(self.pfade, self.assets):
            try:
                if not asset.get_info().get_audio_streams():
                    ergebnis.append(pfad)
            except Exception:
                pass
        return ergebnis

    def index_bei(self, roh_ns):
        """Platz in der Videoliste, zu dem diese Rohzeit gehoert.

        Eindeutig auch dann, wenn dieselbe Datei mehrfach in der Playlist
        steht - anders als die URI des Assets.
        """
        for index, (a, b) in enumerate(self.grenzen):
            if a <= roh_ns < b:
                return index
        return len(self.grenzen) - 1 if self.grenzen else -1

    def stuecke(self, von_ns, bis_ns):
        """Zerlegt einen Rohbereich in (asset, inpoint, dauer, rohstart).

        Zerlegt wird an den Dateigrenzen - und an den Grenzen der
        Ersatz-Tonspuren (Voice Remover mit Sprechstellen): ein Stueck liegt
        danach entweder ganz in einer WAV oder ganz ausserhalb, und
        ton_fuer() kann je Stueck entscheiden. Ohne Ersatz aendert sich
        nichts; die Teilstuecke derselben Datei schliessen luecklos an.
        """
        ergebnis = []
        for asset, (a, b) in zip(self.assets, self.grenzen):
            start = max(von_ns, a)
            ende = min(bis_ns, b)
            if ende - start <= 0:
                continue
            grenzen = {start, ende}
            for von_w, bis_w, _wav, _ton in self.tonersatz_liste(asset):
                for g in (a + von_w, a + bis_w):
                    if start < g < ende:
                        grenzen.add(g)
            punkte = sorted(grenzen)
            for s, e in zip(punkte, punkte[1:]):
                if e - s > 0:
                    ergebnis.append((asset, s - a, e - s, s))
        return ergebnis


# Die Mitglieder von GstVideo.VideoOrientationMethod heissen "IDENTITY", "180",
# "90L", "90R" - also teils keine gueltigen Python-Namen. Sie MUESSEN ueber
# getattr geholt werden. Ein geschriebenes "._180" wirft AttributeError; wird
# der geschluckt und dann IDENTITY zurueckgegeben, steht kopfueber
# aufgenommenes Material im fertigen Video auf dem Kopf. Genau so passiert am
# 29.08.2026 mit GoPro-Material (image-orientation=rotate-180).
_DREHUNG = {"rotate-0": "IDENTITY", "rotate-180": "180"}


def _orientierung(asset):
    """Drehung der Quelle, oder None wenn GES selbst entscheiden soll.

    GES stellt jeden Clip auf AUTO: das Drehelement liest die Kennzeichnung aus
    dem Datenstrom. Kommt sie nicht rechtzeitig an, bleibt der Clip ungedreht -
    deshalb wird sie vorgegeben, WENN sie sich sicher bestimmen laesst.

    Nur 0 und 180 Grad. Bei 90 und 270 vertauschen sich Breite und Hoehe, das
    braucht mehr als eine andere Zahl; dort bleibt es bei AUTO, indem None
    zurueckgegeben wird. Auch wenn gar keine Kennzeichnung da ist: lieber GES
    entscheiden lassen als etwas Falsches festschreiben.
    """
    try:
        for strom in asset.get_info().get_video_streams():
            tags = strom.get_tags()
            if tags is None:
                continue
            ok, wert = tags.get_string("image-orientation")
            if not ok:
                continue
            name = _DREHUNG.get(wert)
            if name is None:
                return None
            return getattr(GstVideo.VideoOrientationMethod, name)
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Timeline
# ---------------------------------------------------------------------------

def _alpha_rampe(element, von_ns, bis_ns, inpoint_ns, start_wert, ziel_wert):
    """Blendet die Deckkraft eines Clips linear auf.

    Die Stuetzstellen einer Steuerquelle werden in MEDIENZEIT ausgewertet, also
    ab dem inpoint des Clips - nicht ab seinem Platz auf der Timeline. Wird das
    verwechselt, liegen die Punkte ausserhalb des Clips und man sieht gar keine
    Blende.
    """
    quelle = GstController.InterpolationControlSource()
    quelle.props.mode = GstController.InterpolationMode.LINEAR
    element.set_control_source(quelle, "alpha", "direct")
    quelle.set(inpoint_ns + von_ns, start_wert)
    quelle.set(inpoint_ns + bis_ns, ziel_wert)


def _kurve_wert(kurve, t):
    """Wert einer stueckweise linearen Kurve [(t, v)] an der Stelle t.

    Vor dem ersten Punkt gilt der erste Wert, nach dem letzten der letzte -
    so beschreibt [(a, 1.0), (b, 0.0)] eine Ausblendung, die vor a voll ist
    und nach b still bleibt, ohne dass die Kurve den Clip kennen muss.
    """
    if not kurve:
        return 1.0
    if t <= kurve[0][0]:
        return kurve[0][1]
    if t >= kurve[-1][0]:
        return kurve[-1][1]
    for (t0, v0), (t1, v1) in zip(kurve, kurve[1:]):
        if t0 <= t <= t1:
            if t1 == t0:
                return v1
            return v0 + (v1 - v0) * (t - t0) / float(t1 - t0)
    return kurve[-1][1]


class _Tonclip:
    """Ein Clip mit Ton und die Huellkurven seiner Lautstaerke.

    Jede Kurve ist [(Ausgabezeit ns, Faktor)], stueckweise linear, in
    AUSGABEZEIT - so lassen sich Rampen beschreiben, ohne zu wissen, aus
    welchen Stuecken eine Blendenhaelfte besteht. Der Faktor des Clips ist
    das PRODUKT aller Kurven: `rampen` teilt er sich mit den anderen Clips
    desselben Teils (die Blendenrampen, die erst beim naechsten Teil bekannt
    werden), `kurven` sind seine eigenen (Daempfung einer Fundstelle,
    Gegenstueck und Naht eines Fuellstuecks - siehe core/verkehr).

    Angewendet wird alles erst am Ende (anwenden): GES kennt nur EINE
    Steuerquelle je Eigenschaft, also muss das Produkt fertig sein.

    Linear wie das Bild, nicht leistungsgleich: Bild und Ton sollen an
    derselben Stelle "halb" sein. Bei zwei unabhaengigen Geraeuschkulissen
    sinkt der Pegel in der Mitte einer Blende dadurch um 3 dB - bei
    Fahrtwind und Strasse kaum zu hoeren.

    Die Bindung MUSS "direct-absolute" sein, nicht "direct" wie bei der
    Deckkraft. "direct" legt den Wert 0..1 auf den BEREICH der Eigenschaft,
    und der reicht bei "volume" bis 10: aus 1.0 wird zehnfache Lautstaerke,
    aus 0.5 fuenffache, alles uebersteuert. Bei "alpha" faellt das nicht auf,
    weil deren Bereich 0..1 ist. Gemessen am 10.09.2026 an einem 440-Hz-Clip
    (RMS 23165 ohne Steuerung): konstant 0.05 ergab mit "direct" 11582,
    mit "direct-absolute" 1158.
    """

    def __init__(self, clip, start_ns, inpoint_ns, dauer_ns, asset, rampen):
        self.clip = clip
        self.start = int(start_ns)
        self.inpoint = int(inpoint_ns)
        self.dauer = int(dauer_ns)
        self.asset = asset
        self.rampen = rampen      # geteilte Liste von Kurven
        self.kurven = []          # eigene Kurven

    def ausgabe(self, medien_s):
        """Sekunde in der Quelldatei -> Ausgabezeit in ns, fuer diesen Clip."""
        return self.start + int(round(medien_s * NS)) - self.inpoint

    def anwenden(self):
        kurven = [k for k in (list(self.rampen) + self.kurven) if k]
        if not kurven:
            return
        ende = self.start + self.dauer
        zeiten = {self.start, ende}
        for kurve in kurven:
            for t, _v in kurve:
                if self.start < t < ende:
                    zeiten.add(int(t))
        punkte = []
        for t in sorted(zeiten):
            wert = 1.0
            for kurve in kurven:
                wert *= _kurve_wert(kurve, t)
            punkte.append((t, max(0.0, min(1.0, wert))))
        if all(abs(v - 1.0) < 1e-6 for _t, v in punkte):
            return
        for element in self.clip.find_track_elements(None, GES.TrackType.AUDIO,
                                                     GES.AudioSource):
            quelle = GstController.InterpolationControlSource()
            quelle.props.mode = GstController.InterpolationMode.LINEAR
            element.set_control_source(quelle, "volume", "direct-absolute")
            for t, v in punkte:
                quelle.set(self.inpoint + (t - self.start), v)


def _verkehr_setzen(tonclips, verkehr_cfg, quellen, timeline, log):
    """Fundstellen des Verkehrs auf die Timeline bringen (core/verkehr).

    Fuer jeden Tonclip, dessen Material eine Fundstelle beruehrt: die
    Daempfungskurve auf den Clip, und je Fuellstueck ein reiner Tonclip aus
    derselben Datei auf einer Fuellebene, mit Gegenstueck und Nahtkurve.
    Die Fuellclips erben die Blendenrampen ihres Teils (rampen), damit sie
    an einer Blende mit ihm zusammen aus- oder einblenden. Fuellebenen
    liegen ganz unten und tragen nur Ton; ein neuer wird angelegt, wenn auf
    keiner vorhandenen Platz ist (zwei Clips duerfen auf einer Ebene nicht
    ueberlappen).

    Rueckgabe: (Fundstellen, Fuellclips, Fuellebenen).
    """
    if not verkehr_cfg:
        return 0, 0, 0
    daempfer = float(verkehr_cfg.get("daempfer_db") or 0)
    analysen = verkehr_cfg.get("analysen") or {}
    # Tiefpass auf jedem Fuellclip (core/verkehr.FUELL_TIEFPASS_*): ein
    # Effekt am Clip, wie der 360-Shader am Bild. audiocheblimit (audiofx,
    # im Bundle) ist ein Tschebyscheff-Filter; mode=low-pass, 4 Pole.
    fuell_hz = int(verkehr_cfg.get("fuell_hz") or 0)
    fuell_anteil = verkehr_cfg.get("fuell_anteil", verkehr.FUELL_ANTEIL_VORGABE)
    tiefpass_fehler = []

    def tiefpass_anhaengen(clip):
        if fuell_hz <= 0:
            return
        try:
            effekt = GES.Effect.new(
                f"audiocheblimit mode=low-pass cutoff={fuell_hz} poles=4")
            if effekt is None or not clip.add_top_effect(effekt, -1):
                raise RuntimeError("effect not accepted")
        except Exception as exc:
            if not tiefpass_fehler:
                log(f"[TRAFFIC] fill low-pass could not be attached ({exc}) "
                    f"- fill clips stay unfiltered")
            tiefpass_fehler.append(exc)
    je_uri = {}
    for pfad, asset in zip(quellen.pfade, quellen.assets):
        # Traegt eine Ersatz-WAV den Ton (Voice Remover), haengen die
        # Tonclips an IHREM Asset, und die Stellen gelten in IHRER Zeit
        # (ges_xfade_main rechnet sie um), wie der inpoint der Tonclips.
        # Die Fuellung kommt trotzdem aus der QUELLDATEI: die WAV traegt nur
        # den behaltenen Bereich, das Stueck davor ist nicht darin.
        # Je Eintrag: (ereignis, Asset fuer die Fuellung).
        liste = quellen.tonersatz_liste(asset)
        if liste:
            for _von, _bis, wav, ton in liste:
                daten = analysen.get(wav)
                if daten:
                    je_uri[ton.get_id()] = [(ev, asset) for ev in daten.get("ereignisse") or []]
        else:
            daten = analysen.get(pfad)
            if daten:
                je_uri[asset.get_id()] = [(ev, asset) for ev in daten.get("ereignisse") or []]
    if daempfer <= 0 or not je_uri:
        return 0, 0, 0

    ebenen = []     # [layer, belegt_bis_ns]

    def ebene_frei(start):
        for eintrag in ebenen:
            if eintrag[1] <= start:
                return eintrag
        layer = timeline.append_layer()
        layer.set_auto_transition(False)
        ebenen.append([layer, 0])
        return ebenen[-1]

    stellen = 0
    fuellclips = 0
    neue = []
    for tc in list(tonclips):
        ereignisse = je_uri.get(tc.asset.get_id())
        if not ereignisse:
            continue
        m_von = tc.inpoint / NS
        m_bis = (tc.inpoint + tc.dauer) / NS
        for ev, fuell_asset in ereignisse:
            if (ev["bis"] + verkehr.RAMPE_S <= m_von
                    or ev["von"] - verkehr.RAMPE_S >= m_bis):
                continue
            kurve = verkehr.daempfung(ev, daempfer)
            if not kurve:
                continue
            tc.kurven.append([(tc.ausgabe(t), v) for t, v in kurve])
            stellen += 1
            stuecke = verkehr.fuellstuecke(ev)
            for i, (q, lage, dauer) in enumerate(stuecke):
                a_s = ev["von"] + lage
                a = max(a_s, m_von)
                b = min(a_s + dauer, m_bis)
                if b - a < verkehr.RAHMEN_S:
                    continue
                start = tc.ausgabe(a)
                inpoint = int(round((q + (a - a_s)) * NS))
                laenge = int(round((b - a) * NS))
                eintrag = ebene_frei(start)
                clip = eintrag[0].add_asset(fuell_asset, start, inpoint, laenge,
                                            GES.TrackType.AUDIO)
                if clip is None:
                    log(f"[TRAFFIC] fill clip at {start / NS:.2f}s could not "
                        f"be inserted")
                    continue
                eintrag[1] = start + laenge
                tiefpass_anhaengen(clip)
                fc = _Tonclip(clip, start, inpoint, laenge, fuell_asset, tc.rampen)
                fc.kurven.append([(tc.ausgabe(t), v)
                                  for t, v in verkehr.fuellpegel(
                                      kurve, daempfer, fuell_anteil,
                                      ev.get("fuellung_db", 0.0))])
                fc.kurven.append([(tc.ausgabe(ev["von"] + t), v)
                                  for t, v in verkehr.fuellkurve(stuecke, i)])
                neue.append(fc)
                fuellclips += 1
    tonclips.extend(neue)
    return stellen, fuellclips, len(ebenen)


def _raster(sekunden, fps_n, fps_d):
    """Sekunden auf das Bildraster der ZIELrate legen, Ergebnis in Nanosekunden.

    Ohne das landen Clipgrenzen zwischen zwei Bildern, und der Encoder muss
    auf- oder abrunden. Beim ersten Lauf kamen so 1827 statt 1825 Bilder
    heraus - zwei zu viel, und damit waere die GPX-Kopplung verschoben. Alle
    Zeiten der Timeline gehen deshalb durch diese Funktion.
    """
    bilder = int(round(sekunden * fps_n / float(fps_d)))
    return bilder * fps_d * NS // fps_n


def _blicke_liste(quellen, view360_cfg):
    """
    Blickwinkel je Playlist-Eintrag, in der Reihenfolge der Videoliste.

    Leere Liste heisst: 360 ist aus, es wird nichts projiziert.

    NICHT ueber die URI des Assets zuordnen: steht dieselbe Datei zweimal in
    der Playlist, liefert GES beidemal DASSELBE Asset, und der zweite
    Blickwinkel wuerde den ersten verdraengen. Eindeutig ist der Platz auf der
    Rohzeitachse - siehe _blick_fuer().
    """
    if not view360_cfg or not view360_cfg.get("enabled"):
        return []
    ansichten = view360_cfg.get("views") or []
    return [view360.Blickwinkel.aus_dict(
                ansichten[i] if i < len(ansichten) else None)
            for i in range(len(quellen.assets))]


def _stuecke_berechnen(skip_list, gesamt_s):
    """Die Teilstuecke der Timeline aus der Schnittliste.

    Rueckgabe je Stueck: [von, bis, blende_davor, blende_danach] in
    Rohsekunden - der Bereich zwischen zwei Kanten, und wie lang die Blende
    an seiner vorderen und hinteren Kante ist. Die halben Blenden reichen
    ueber von/bis hinaus, siehe _rohbereich().
    """
    keeps = _keep_segmente(skip_list, gesamt_s)

    # Schnitte, die INNERHALB des behaltenen Materials liegen: sie erzeugen
    # keine neue Datei, sondern eine Kante in der Timeline.
    kanten = []
    for s, e, v in skip_list:
        if v in (-2, -1):
            continue
        kanten.append((float(s), float(e), max(0.0, float(v))))
    kanten.sort()

    stuecke = []
    for k_von, k_bis in keeps:
        grenzen = [k_von]
        for s, e, _v in kanten:
            if k_von <= s and e <= k_bis:
                grenzen += [s, e]
        grenzen.append(k_bis)
        for i in range(0, len(grenzen) - 1, 2):
            von, bis = grenzen[i], grenzen[i + 1]
            if bis - von <= 0:
                continue
            blende_davor = 0.0
            blende_danach = 0.0
            for s, e, v in kanten:
                if v <= 0:
                    continue
                if abs(e - von) < 1e-6:
                    blende_davor = v
                if abs(s - bis) < 1e-6:
                    blende_danach = v
            stuecke.append([von, bis, blende_davor, blende_danach])
    return stuecke


def _rohbereich(von, bis, bl_davor, bl_danach):
    """Welches Rohmaterial ein Stueck wirklich braucht.

    Das Stueck reicht eine halbe Blende ueber seine hintere Kante hinaus und
    beginnt eine halbe Blende vor seiner vorderen Kante - genau das
    Material, das ohne Blende weggeschnitten worden waere. Ein Stueck muss
    lang genug fuer seine beiden halben Blenden sein, sonst faellt die
    Blende weg.

    Rueckgabe: (roh_von, roh_bis, bl_davor, bl_danach, halb_davor, halb_danach)
    """
    halb_davor = bl_davor / 2.0
    halb_danach = bl_danach / 2.0
    if halb_davor + halb_danach >= (bis - von):
        halb_davor = halb_danach = 0.0
        bl_davor = bl_danach = 0.0
    return (von - halb_davor, bis + halb_danach, bl_davor, bl_danach,
            halb_davor, halb_danach)


def _ton_bereiche(quellen, stuecke, rand_s):
    """Welche Bereiche jeder Quelldatei der Ton wirklich braucht.

    Fuer den Voice Remover: nur die Rohbereiche der Stuecke werden
    ausgelesen und getrennt, nicht die ganze Datei - bei einem Schnitt von
    vier Minuten aus fuenf spart das vier Fuenftel der Rechenzeit. Jeder
    Bereich bekommt rand_s Sekunden Rand auf beiden Seiten: Kontext fuer das
    Modell an den Kanten, und Luft fuer das Bildraster. Bereiche, die sich
    beruehren oder ueberlappen, werden verschmolzen.

    Rueckgabe: {Quellpfad: [(von_s, bis_s), ...]} in Sekunden DER DATEI.
    """
    ergebnis = {}
    for pfad, (a_ns, b_ns) in zip(quellen.pfade, quellen.grenzen):
        a, b = a_ns / NS, b_ns / NS
        liste = []
        for stueck in stuecke:
            roh_von, roh_bis = _rohbereich(*stueck)[:2]
            von = max(a, roh_von - rand_s)
            bis = min(b, roh_bis + rand_s)
            if bis - von > 0:
                liste.append([von - a, bis - a])
        liste.sort()
        verschmolzen = []
        for von, bis in liste:
            if verschmolzen and von <= verschmolzen[-1][1]:
                verschmolzen[-1][1] = max(verschmolzen[-1][1], bis)
            else:
                verschmolzen.append([von, bis])
        if verschmolzen:
            ergebnis.setdefault(pfad, [])
            for von, bis in verschmolzen:
                if (von, bis) not in ergebnis[pfad]:
                    ergebnis[pfad].append((round(von, 3), round(bis, 3)))
    return ergebnis


def _bereiche_beschraenken(bereiche, stellen, rand_s):
    """Die gebrauchten Bereiche je Datei auf die Sprechstellen eindampfen.

    bereiche: {pfad: [(von, bis)]} aus _ton_bereiche; stellen: {pfad:
    [[von, bis], ...]}. Rueckgabe in derselben Form: je Sprechstelle (mit
    rand_s Rand) der Teil, der in einem gebrauchten Bereich liegt;
    Ueberlappungen verschmolzen. Eine Datei ohne Sprechstellen faellt weg.
    """
    ergebnis = {}
    for pfad, liste in bereiche.items():
        marken = stellen.get(pfad) or []
        teile = []
        for von, bis in liste:
            for m_von, m_bis in marken:
                a = max(von, float(m_von) - rand_s)
                b = min(bis, float(m_bis) + rand_s)
                if b - a > 0:
                    teile.append([a, b])
        teile.sort()
        verschmolzen = []
        for a, b in teile:
            if verschmolzen and a <= verschmolzen[-1][1]:
                verschmolzen[-1][1] = max(verschmolzen[-1][1], b)
            else:
                verschmolzen.append([a, b])
        if verschmolzen:
            ergebnis[pfad] = [(round(a, 3), round(b, 3)) for a, b in verschmolzen]
    return ergebnis


def _timeline_bauen(quellen, skip_list, overlay_list, breite, hoehe, fps_n, fps_d,
                    log, blicke=None, merge_fades=None, verkehr_cfg=None,
                    kurve=None, rolls=None):
    """verkehr_cfg: None, oder {"daempfer_db": dB, "analysen": {pfad: daten}}
    mit den Fundstellen aus core/verkehr.analyse - siehe _verkehr_setzen.

    kurve: eingefrorener Blickverlauf (core/blickverlauf.Kurve) oder None.
    Mit Kurve bekommt jeder Quellclip eine Probe, die den Blick je Bild
    setzt - derselbe Weg wie in der Vorschau (core/ges_backend). Standbilder
    der Merge-Fades bekommen den festen Wert der Kurve an ihrer Rohzeit."""
    timeline = GES.Timeline.new_audio_video()
    blicke = blicke or []
    rolls = rolls or []          # Horizontkorrektur je Video, Radiant
    aspect = view360.ziel_aspect(breite, hoehe)
    # (effekt, rohstart_s, von_s, bis_s, grundblick, roll) - die Proben
    # kommen erst nach dem commit_sync() dran, vorher gibt es das
    # Shader-Element noch nicht.
    proben = []

    def roll_fuer(rohstart):
        index = quellen.index_bei(rohstart)
        return float(rolls[index]) if 0 <= index < len(rolls) else 0.0

    def blick_fuer(rohstart, statisch=False):
        """Blickwinkel des Videos, aus dem dieses Stueck stammt.

        statisch=True: der Wert der Kurve an dieser Rohzeit (fuer Clips
        ohne Probe), sonst der feste Blick der Datei."""
        if not blicke:
            return None
        index = quellen.index_bei(rohstart)
        if not (0 <= index < len(blicke)):
            return None
        if statisch and kurve is not None:
            von, bis = quellen.grenzen[index]
            blick = kurve.blick_bei(rohstart / NS, von / NS, bis / NS,
                                    blicke[index])
            if blick is not None:
                return blick
        return blicke[index]

    def ns(sekunden):
        return _raster(sekunden, fps_n, fps_d)

    # Zielformat einmal zentral: der Compositor rechnet dann in dieser Groesse
    # und encodebin bekommt bereits fertige Bilder. Das ersetzt ffmpegs
    # "scale=BREITE:-2" und "-r FPS".
    for track in timeline.get_tracks():
        if track.get_property("track-type") == GES.TrackType.VIDEO:
            track.set_restriction_caps(Gst.Caps.from_string(
                f"video/x-raw,width={breite},height={hoehe},"
                f"framerate={fps_n}/{fps_d}"))
        elif track.get_property("track-type") == GES.TrackType.AUDIO:
            # Die Abtastrate der Quelle behalten - siehe _Quellen.tonrate().
            # Format und Kanaele bleiben bei der GES-Vorgabe.
            track.set_restriction_caps(Gst.Caps.from_string(
                f"audio/x-raw,format=S32LE,channels=2,layout=interleaved,"
                f"rate={quellen.tonrate()}"))

    # Layer 0 liegt in GES OBEN. Das Grundmaterial kommt deshalb nach unten,
    # die einblendende Seite einer Ueberblendung nach oben.
    # Overlays bekommen eine eigene Ebene, sonst koennen sie zeitlich mit einer
    # Blendenhaelfte kollidieren - zwei Clips duerfen auf derselben Ebene nicht
    # ueberlappen.
    # Die Standbilder des Merge-Fade (siehe _merge_fades_setzen) liegen
    # unter den Overlays und ueber den Blendenhaelften: ein Logo soll auch
    # ueber der Naht sichtbar bleiben, und auf der Ebene der Blendenhaelften
    # koennte ein Standbild zeitlich mit einer Blende kollidieren.
    ovl_ebene = timeline.append_layer()  # Prioritaet 0 - ganz oben
    naht_ebene = timeline.append_layer() # Prioritaet 1 - Standbilder der Naht
    oben = timeline.append_layer()       # Prioritaet 2 - Blendenhaelften
    unten = timeline.append_layer()      # Prioritaet 3 - Grundmaterial
    for ebene in (ovl_ebene, naht_ebene, oben, unten):
        ebene.set_auto_transition(False)

    def clip_setzen(layer, asset, start, inpoint, dauer, rohstart=0):
        # Hat die Quelle fuer dieses Stueck eine Ersatz-Tonspur (Voice
        # Remover), kommt von ihr nur das BILD; den Ton legt ton_setzen() aus
        # der WAV daneben. Dieselbe Frage dort - beide muessen gleich
        # entscheiden, sonst gibt es den Ton doppelt oder gar nicht.
        typ = (GES.TrackType.VIDEO if quellen.ton_fuer(asset, inpoint, dauer)
               else GES.TrackType.UNKNOWN)
        clip = layer.add_asset(asset, start, inpoint, dauer, typ)
        if clip is None:
            raise GesRenderError("Clip could not be inserted")
        richtung = _orientierung(asset)
        if richtung is not None:
            for element in clip.find_track_elements(None, GES.TrackType.VIDEO,
                                                    GES.VideoSource):
                element.set_child_property("video-direction", richtung)
        # 360: derselbe Shader wie in der Vorschau (core/view360.py). Jedes
        # Stueck geht hier durch, auch die Haelften einer Blende - beide werden
        # einzeln projiziert und danach ueber die alpha-Rampe gemischt, was
        # richtig ist: gemischt wird im fertigen Bild, nicht auf der Kugel.
        # Quellclips bekommen die Probe fuer den Blickverlauf (ihr
        # Zeitstempel ist die Zeit in der Datei, gemessen), alles andere -
        # die Standbilder der Merge-Fades - den festen Wert an der Kante.
        ist_quelle = any(asset is a for a in quellen.assets)
        blick = blick_fuer(rohstart, statisch=not ist_quelle)
        if blick is not None:
            roll = roll_fuer(rohstart)
            effekt = view360.effekt_anhaengen(clip, blick, aspect, roll)
            if effekt is None:
                raise GesRenderError(
                    "360 effect could not be attached: "
                    + (view360.fehlgrund() or "unbekannter Grund"))
            view360.rahmen_setzen(clip, breite, hoehe)
            if kurve is not None and ist_quelle:
                index = quellen.index_bei(rohstart)
                von, bis = quellen.grenzen[index]
                proben.append((effekt, von / NS, von / NS, bis / NS,
                               blicke[index], roll))
        return clip

    def ton_setzen(layer, clip, asset, start, inpoint, dauer):
        """Der Clip, der den TON dieses Stuecks traegt, und sein Asset.

        Ohne Ersatz ist das der Clip selbst (Bild und Ton aus der Quelle).
        Mit Ersatz (Voice Remover) ein reiner Tonclip aus der WAV auf
        derselben Ebene, zeitgleich zum Bild; die WAV beginnt wie die Datei
        bei 0, der inpoint gilt also unveraendert. Ist die WAV ein paar
        Millisekunden kuerzer als der Container (AAC-Vorlauf), wird der
        Tonclip entsprechend gekuerzt - GES nimmt keinen Clip ueber das
        Ende seines Assets hinaus.
        """
        gefunden = quellen.ton_fuer(asset, inpoint, dauer)
        if gefunden is None:
            return clip, asset
        ersatz, wav_inpoint, _wav = gefunden
        rest = ersatz.get_duration() - wav_inpoint
        laenge = min(dauer, rest)
        if laenge <= 0:
            return clip, asset
        ton = layer.add_asset(ersatz, start, wav_inpoint, laenge, GES.TrackType.AUDIO)
        if ton is None:
            raise GesRenderError("Replacement audio clip could not be inserted")
        return ton, ersatz

    stuecke = _stuecke_berechnen(skip_list, quellen.gesamt_ns / NS)

    # ---- auf die Timeline legen -------------------------------------------
    zeit_ns = 0
    blenden = 0
    abbildung = []   # (roh_von, roh_bis, ausgabe_start_ns) je Teilstueck
    # Alle Clips mit Ton (_Tonclip) - ihre Lautstaerkekurven werden ganz am
    # Ende angewendet. `vorige_rampen` ist die geteilte Rampenliste der
    # Stuecke des VORIGEN Teils auf der unteren Ebene: ueberlappt sie die
    # einblendende Haelfte des naechsten Teils, kommt dort die Ausblendung
    # hinein - genau dann und nur dann, wenn auch das Bild blendet.
    tonclips = []
    vorige_rampen = []
    for index, stueck in enumerate(stuecke):
        von, bis = stueck[0], stueck[1]
        roh_von, roh_bis, bl_davor, bl_danach, halb_davor, halb_danach = \
            _rohbereich(*stueck)

        # GES zaehlt die Endkante mit: eine Timeline ueber 60 Bilder liefert 61
        # Bilder, das letzte liegt genau auf der Grenze. ffmpeg laesst es weg
        # ("-t" ist ausschliesslich). Gemessen an einem Einzelclip: 61 statt 60,
        # und das 61. Bild ist echtes Material, keine Wiederholung. Damit beide
        # Wege dieselbe Bildanzahl liefern, endet das letzte Stueck ein Bild
        # frueher.
        if index == len(stuecke) - 1:
            ein_bild = fps_d / float(fps_n)
            if roh_bis - roh_von > ein_bild:
                roh_bis -= ein_bild

        # Anfang dieses Stuecks auf der Rohzeitachse und in der Ausgabe. Beides
        # wird gebraucht, um die Overlays umzurechnen: deren Zeiten stehen in
        # der Konfiguration in ROHZEIT, auf der Timeline zaehlt aber die
        # Ausgabezeit. Ohne die Umrechnung landet ein Overlay bei Rohsekunde
        # 2108 auch auf Timeline-Sekunde 2108 - die Ausgabe wird dadurch
        # zigfach zu lang und hinten schwarz.
        roh_anfang = roh_von
        out_anfang = zeit_ns

        # Die einblendende Haelfte liegt oben und ueberlappt den Vorgaenger.
        if bl_davor > 0 and index > 0:
            blende_ns = ns(bl_davor)
            start_ns = zeit_ns - blende_ns
            out_anfang = start_ns
            # Ton der einblendenden Haelfte: wie das Bild von 0 auf 1 ueber
            # die ganze Blende - als Kurve in Ausgabezeit, damit es auch
            # stimmt, wenn die Haelfte an einer Dateigrenze aus zwei
            # Stuecken besteht.
            rampen_oben = [[(start_ns, 0.0), (start_ns + blende_ns, 1.0)]]
            for asset, inpoint, dauer, rohstart in quellen.stuecke(
                    ns(roh_von), ns(roh_von + bl_davor)):
                start = start_ns + (rohstart - ns(roh_von))
                clip = clip_setzen(oben, asset, start, inpoint, dauer, rohstart)
                for element in clip.find_track_elements(None, GES.TrackType.VIDEO,
                                                        GES.VideoSource):
                    _alpha_rampe(element, 0, blende_ns, inpoint, 0.0, 1.0)
                ton, tonasset = ton_setzen(oben, clip, asset, start, inpoint, dauer)
                tonclips.append(_Tonclip(ton, start, ton.get_inpoint(), dauer,
                                         tonasset, rampen_oben))
            # Ton der ausblendenden Seite: der vorige Teil laeuft unten
            # ueber die ganze Blende weiter, sein Pegel geht auf 0.
            vorige_rampen.append([(start_ns, 1.0), (start_ns + blende_ns, 0.0)])
            blenden += 1
            roh_von = roh_von + bl_davor

        # Der Rest des Stuecks liegt unten und schliesst luecklos an.
        vorige_rampen = []
        for asset, inpoint, dauer, rohstart in quellen.stuecke(
                ns(roh_von), ns(roh_bis)):
            start = zeit_ns + (rohstart - ns(roh_von))
            clip = clip_setzen(unten, asset, start, inpoint, dauer, rohstart)
            ton, tonasset = ton_setzen(unten, clip, asset, start, inpoint, dauer)
            # inpoint des TONclips: bei einer Ersatz-WAV zaehlt er ab deren
            # Anfang, nicht ab dem der Quelldatei.
            tonclips.append(_Tonclip(ton, start, ton.get_inpoint(), dauer,
                                     tonasset, vorige_rampen))

        abbildung.append((roh_anfang, roh_bis, out_anfang))
        zeit_ns += ns(roh_bis) - ns(roh_von)

    stellen, fuellclips, fuellebenen = _verkehr_setzen(
        tonclips, verkehr_cfg, quellen, timeline, log)
    for tc in tonclips:
        tc.anwenden()

    _overlays_setzen(ovl_ebene, overlay_list, breite, hoehe, abbildung,
                     fps_n, fps_d, log)
    naehte = _merge_fades_setzen(naht_ebene, merge_fades, quellen, abbildung,
                                 zeit_ns, breite, hoehe, ns, clip_setzen, log)

    timeline.commit_sync()
    if proben:
        fehl = 0
        for effekt, rohstart_s, von_s, bis_s, grund, roll in proben:
            if not view360.probe_anhaengen(effekt, rohstart_s, von_s, bis_s,
                                           lambda: kurve, aspect,
                                           lambda g=grund: g,
                                           lambda r=roll: r):
                fehl += 1
        if fehl:
            raise GesRenderError(
                f"360 keyframes: probe could not be attached to {fehl} clip(s)")
        log(f"[GES] 360 keyframes: {len(kurve)} keyframe(s), "
            f"{len(proben)} clip(s) follow the view path")
    gesamt = timeline.get_duration()
    log(f"[GES] Timeline: {len(stuecke)} piece(s), {blenden} crossfade(s), "
        f"{naehte} merge-fade(s), "
        f"{gesamt / NS:.6f}s at {breite}x{hoehe} @ {fps_n}/{fps_d}")
    if verkehr_cfg:
        hz = int(verkehr_cfg.get("fuell_hz") or 0)
        log(f"[TRAFFIC] {stellen} spot(s) turned down by "
            f"{verkehr_cfg.get('daempfer_db')} dB, {fuellclips} fill clip(s) "
            f"on {fuellebenen} layer(s) at "
            f"{verkehr_cfg.get('fuell_anteil', verkehr.FUELL_ANTEIL_VORGABE)} %, "
            + (f"low-passed at {hz} Hz" if hz else "unfiltered"))

    # Fuer Export2GoPro (core/export2gopro): welche Ausgabesekunde aus
    # welcher Rohsekunde und Datei stammt - damit die Bewegungsdaten der
    # Original-GoPros passend zu den Schnitten uebernommen werden. Nur
    # gemerkt, am Render aendert das nichts.
    global LETZTE_ZUORDNUNG
    LETZTE_ZUORDNUNG = {
        "stuecke": [[roh_von, roh_bis, out_ns / NS]
                    for roh_von, roh_bis, out_ns in abbildung],
        "dateien": [[pfad, a / NS, b / NS]
                    for pfad, (a, b) in zip(quellen.pfade, quellen.grenzen)],
    }
    return timeline, gesamt


def _merge_fades_setzen(layer, merge_fades, quellen, abbildung, gesamt_ns,
                        breite, hoehe, ns, clip_setzen, log):
    """Merge-Fades an Dateigrenzen: ein Uebergang, der nichts wegnimmt.

    merge_fades: [[naht_s, laenge_s], ...] - die Naht als ROHZEIT, also die
    Grenze zwischen zwei Dateien der Videoliste, und die Gesamtlaenge des
    Uebergangs.

    Beide Videos laufen an der Naht ungekuerzt weiter. Ein echter Crossfade
    braeuchte Material, das sich ueberlappt, und das gibt es an einer Naht
    nicht: das eine Video ist zu Ende, das andere faengt gerade an. Statt
    dessen wird in der letzten halben Laenge vor der Naht das ERSTE Bild des
    folgenden Videos als Standbild von 0 auf 50 Prozent eingeblendet, und in
    der ersten halben Laenge danach das LETZTE Bild des vorigen Videos von
    50 auf 0 Prozent ausgeblendet. Genau auf der Naht zeigen beide Seiten
    dasselbe Mischbild - es gibt keinen Sprung, kein Schwarz, keine Zeitlupe,
    und die Ausgabe ist exakt so lang wie ohne den Uebergang. Nachgestellt
    am 09.09.2026 mit test501.mp4 und 60fps.mp4.

    Die Standbilder kommen GEDREHT aus core/standbild: GES dreht das
    Quellmaterial daneben nach seiner Kennzeichnung, ein PNG traegt keine.
    Den 360-Blick bekommen sie ueber clip_setzen wie jedes andere Stueck,
    zugeordnet ueber die Rohzeit des Videos, aus dem sie stammen.

    Eine Naht, die in einem Schnitt liegt, kommt im Ergebnis nicht vor - dort
    gibt es auch nichts einzublenden. Das ist keine Regel, sondern die Lage.
    """
    if not merge_fades:
        return 0
    from core.standbild import standbild

    anzahl = 0
    belegt_bis = -1     # Ende des zuletzt gelegten Standbilds auf der Ebene
    for eintrag in merge_fades:
        try:
            naht_s, laenge = float(eintrag[0]), float(eintrag[1])
        except (TypeError, ValueError, IndexError):
            continue
        if laenge <= 0:
            continue

        # Welche Naht ist gemeint? Die Grenzen hier stammen aus den Dauern,
        # die GES in den Dateien sieht; die Rohzeit aus der Konfiguration aus
        # den Dauern der Playlist. Beide koennen um ein Bild auseinander
        # liegen, deshalb eine Toleranz von einer Zehntelsekunde.
        naht_ns = int(round(naht_s * NS))
        index = None
        for i, (_a, b) in enumerate(quellen.grenzen[:-1]):
            if abs(b - naht_ns) <= NS // 10:
                index = i
                break
        if index is None:
            log(f"[GES] Merge-fade at {naht_s:.2f}s: no file join there, skipped")
            continue
        out_ns = _auf_ausgabe(naht_s, abbildung)
        if out_ns is None:
            log(f"[GES] Merge-fade at {naht_s:.2f}s: the join lies inside a "
                f"cut and does not appear in the output, skipped")
            continue

        vorher, nachher = quellen.pfade[index], quellen.pfade[index + 1]
        png_letztes = standbild(vorher, None, gedreht=True)
        png_erstes = standbild(nachher, 0.0, gedreht=True)
        if not png_letztes or not png_erstes:
            log(f"[GES] Merge-fade at {naht_s:.2f}s: still image could not be "
                f"taken, the join stays hard")
            continue

        halb = ns(laenge / 2.0)
        if halb <= 0:
            continue
        # Nicht ueber Anfang und Ende der Ausgabe hinaus - dort ist nichts.
        von = max(0, out_ns - halb)
        bis = min(gesamt_ns, out_ns + halb)
        if von < belegt_bis:
            log(f"[GES] Merge-fade at {naht_s:.2f}s overlaps the previous "
                f"one, skipped")
            continue

        # (PNG, Anfang, Ende, Deckkraft am Anfang, Deckkraft am Ende,
        #  Rohzeit des Videos, aus dem das Bild stammt - fuer den 360-Blick)
        teile = (
            (png_erstes, von, out_ns, 0.0, 0.5, quellen.grenzen[index + 1][0]),
            (png_letztes, out_ns, bis, 0.5, 0.0, max(0, naht_ns - 1)),
        )
        gelegt = 0
        for png, start, ende, deck_von, deck_bis, rohstart in teile:
            dauer = ende - start
            if dauer <= 0:
                continue
            try:
                asset = GES.UriClipAsset.request_sync(
                    GLib.filename_to_uri(os.path.abspath(png), None))
            except Exception as exc:
                log(f"[GES] Still image not loadable ({png}): {exc}")
                continue
            clip = clip_setzen(layer, asset, start, 0, dauer, rohstart)
            for element in clip.find_track_elements(None, GES.TrackType.VIDEO,
                                                    GES.VideoSource):
                # Randlos ueber das ganze Bild - sonst laege das PNG in seiner
                # eigenen Groesse im Bild, bei 4K-Material also beschnitten.
                element.set_child_property("posx", 0)
                element.set_child_property("posy", 0)
                element.set_child_property("width", int(breite))
                element.set_child_property("height", int(hoehe))
                _alpha_rampe(element, 0, dauer, 0, deck_von, deck_bis)
            gelegt += 1
        if gelegt:
            anzahl += 1
            belegt_bis = bis
            log(f"[GES] Merge-fade at {naht_s:.2f}s "
                f"({os.path.basename(vorher)} | {os.path.basename(nachher)}): "
                f"{laenge:.1f}s, output {von / NS:.2f}s - {bis / NS:.2f}s")
    return anzahl


def _zahl(wert, gross, klein):
    """Wertet eine Overlay-Koordinate aus.

    Zahlen werden direkt uebernommen. Ausdruecke wie "(W-w)/2" oder "H-h-10"
    kommen aus der ffmpeg-Welt und werden mit denselben Namen ausgewertet.
    """
    if isinstance(wert, (int, float)):
        return int(round(wert))
    text = str(wert).strip()
    if not text:
        return 0
    umgebung = {"W": gross[0], "H": gross[1], "w": klein[0], "h": klein[1],
                "main_w": gross[0], "main_h": gross[1],
                "overlay_w": klein[0], "overlay_h": klein[1]}
    try:
        return int(round(eval(text, {"__builtins__": {}}, umgebung)))
    except Exception:
        return 0


def _beschleunigen(timeline, faktor, log):
    """Die fertige Timeline um `faktor` beschleunigen (Export2GoPro, 7.08).

    Der Aufbau (_timeline_bauen) bleibt unveraendert; danach bekommt jeder
    Bildclip einen Zeit-Effekt, Lage und Laenge werden durch den Faktor
    geteilt. Blenden- und Overlay-Rampen liegen in der Zeit des Clips selbst
    und stimmen deshalb weiter. Der Ton faellt weg (Spur entfernt).

    Effekt: "identity single-segment=true ! videorate", nicht videorate
    allein. Mit einem inpoint > 0 teilt videorate den Segmentstart durch
    den Faktor, die Zeitstempel der Bilder aber nicht - es zeigt dann bis
    zum Aufholen das erste Bild (gemessen 27.12.2026, GES 1.28.6: 30 s ab
    Sekunde 60 mit Faktor 3 ergaben 10 s Standbild). identity mit
    single-segment laesst die Zeit vorher bei 0 beginnen; damit zeigte
    Ausgabesekunde 5 Quellsekunde 75 und 9,5 Quellsekunde 88,5.
    Rueckgabe: neue Gesamtlaenge in ns.
    """
    for spur in list(timeline.get_tracks()):
        if spur.get_property("track-type") == GES.TrackType.AUDIO:
            timeline.remove_track(spur)
    clips = []
    for ebene in timeline.get_layers():
        for clip in ebene.get_clips():
            clips.append((clip.get_start(), ebene, clip))
    clips.sort(key=lambda e: e[0])
    bild = 0
    for start, ebene, clip in clips:
        if not clip.find_track_elements(None, GES.TrackType.VIDEO, GES.Source):
            ebene.remove_clip(clip)          # nur Ton - gibt es nicht mehr
            continue
        # Erst kuerzen, dann den Effekt: mit dem Effekt allein waere der
        # Clip bei voller Laenge zu lang fuer sein Material.
        clip.set_duration(max(1, int(round(clip.get_duration() / faktor))))
        effekt = GES.Effect.new("identity single-segment=true ! videorate")
        if not clip.add(effekt):
            raise GesRenderError("Speed effect could not be attached")
        effekt.set_child_property("rate", float(faktor))
        if not clip.set_start(int(round(start / faktor))):
            raise GesRenderError("Clip could not be moved for the speed change")
        bild += 1
    timeline.commit_sync()
    global LETZTE_ZUORDNUNG
    if LETZTE_ZUORDNUNG is not None:
        LETZTE_ZUORDNUNG["faktor"] = float(faktor)
    gesamt = timeline.get_duration()
    log(f"[GES] Speed x{faktor:.2f}: {bild} clip(s), new length "
        f"{gesamt / NS:.3f}s, no audio")
    return gesamt


def _auf_ausgabe(rohzeit, abbildung):
    """Rohzeit -> Zeit in der fertigen Ausgabe (Nanosekunden), oder None.

    None heisst: dieser Zeitpunkt wurde weggeschnitten und kommt im Ergebnis
    gar nicht vor.
    """
    for roh_von, roh_bis, out_ns in abbildung:
        if roh_von <= rohzeit <= roh_bis:
            return out_ns + int(round((rohzeit - roh_von) * NS))
    return None


def _overlays_setzen(layer, overlay_list, breite, hoehe, abbildung,
                     fps_n, fps_d, log):
    for ovl in overlay_list or []:
        bild = ovl.get("image") or ""
        if not bild or not os.path.isfile(bild):
            log(f"[GES] Overlay skipped, file missing: {bild}")
            continue
        # GIF ist als Overlay gesperrt (core/ges_backend.ist_gif): GES haengt
        # damit. Ein GIF aus einem alten Projekt faellt hier heraus, statt
        # den Export einfrieren zu lassen.
        if bild.lower().endswith(".gif"):
            log(f"[GES] Overlay skipped, GIF not supported "
                f"(please use PNG): {bild}")
            continue
        roh_start = float(ovl.get("start", 0.0))
        roh_ende = float(ovl.get("end", 0.0))
        if roh_ende <= roh_start:
            continue

        # Die Zeiten in der Konfiguration sind ROHZEITEN, die Timeline zaehlt
        # Ausgabezeit. Faellt ein Overlay ganz in einen Schnitt, entfaellt es;
        # ragt es hinein, wird es auf den sichtbaren Teil gestutzt.
        start_ns = _auf_ausgabe(roh_start, abbildung)
        ende_ns = _auf_ausgabe(roh_ende, abbildung)
        if start_ns is None and ende_ns is None:
            log(f"[GES] Overlay {os.path.basename(bild)} lies completely inside "
                f"a cut ({roh_start:.2f}s - {roh_ende:.2f}s) and is dropped")
            continue
        if start_ns is None:
            for roh_von, _rb, out_ns in abbildung:
                if roh_start <= roh_von:
                    start_ns = out_ns
                    break
        if ende_ns is None:
            for roh_von, roh_bis, out_ns in abbildung:
                if roh_von <= roh_ende:
                    ende_ns = out_ns + int(round((roh_bis - roh_von) * NS))
        if start_ns is None or ende_ns is None or ende_ns <= start_ns:
            log(f"[GES] Overlay {os.path.basename(bild)} could not be placed "
                f"and is dropped")
            continue
        start, ende = start_ns / NS, ende_ns / NS

        try:
            uri = GLib.filename_to_uri(os.path.abspath(bild), None)
            asset = GES.UriClipAsset.request_sync(uri)
        except Exception as exc:
            log(f"[GES] Overlay not loadable ({bild}): {exc}")
            continue

        dauer_ns = ende_ns - start_ns
        clip = layer.add_asset(asset, start_ns, 0, dauer_ns,
                               GES.TrackType.VIDEO)
        if clip is None:
            log(f"[GES] Overlay could not be inserted: {bild}")
            continue

        # Groesse des Bildes ermitteln, damit Ausdruecke wie "(W-w)/2" stimmen.
        try:
            strom = asset.get_info().get_video_streams()[0]
            bw, bh = strom.get_width(), strom.get_height()
        except Exception:
            bw = bh = 0
        faktor = float(ovl.get("scale", 1.0) or 1.0)
        zw = max(1, int(round(bw * faktor))) if bw else 0
        zh = max(1, int(round(bh * faktor))) if bh else 0

        ein = float(ovl.get("fade_in", 0) or 0)
        aus = float(ovl.get("fade_out", 0) or 0)

        for element in clip.find_track_elements(None, GES.TrackType.VIDEO,
                                                GES.VideoSource):
            if zw and zh:
                element.set_child_property("width", zw)
                element.set_child_property("height", zh)
            element.set_child_property("posx", _zahl(ovl.get("x", 0),
                                                     (breite, hoehe), (zw, zh)))
            element.set_child_property("posy", _zahl(ovl.get("y", 0),
                                                     (breite, hoehe), (zw, zh)))
            if ein > 0 or aus > 0:
                quelle = GstController.InterpolationControlSource()
                quelle.props.mode = GstController.InterpolationMode.LINEAR
                element.set_control_source(quelle, "alpha", "direct")
                quelle.set(0, 0.0 if ein > 0 else 1.0)
                if ein > 0:
                    quelle.set(int(round(ein * NS)), 1.0)
                if aus > 0:
                    quelle.set(max(0, dauer_ns - int(round(aus * NS))), 1.0)
                    quelle.set(dauer_ns, 0.0)
                else:
                    quelle.set(dauer_ns, 1.0)
        log(f"[GES] Overlay {os.path.basename(bild)}: raw "
            f"{roh_start:.2f}s - {roh_ende:.2f}s  ->  output "
            f"{start:.2f}s - {ende:.2f}s")


# ---------------------------------------------------------------------------
# Encoding-Profil
# ---------------------------------------------------------------------------

def _profil(encoder, hw_encode, crf, preset, bitrate_mbps, log, audio=None,
            eingangsformat=None):
    """Das Encoding-Profil fuer encodebin.

    audio: None fuer ein Video ohne Tonspur (so war es bis 6.14, und so
    laeuft weiterhin der Probelauf der Hardware-Erkennung), sonst die
    Bitrate der AAC-Tonspur in kbit/s.

    eingangsformat: None (Vorgabe) oder ein Caps-String, den encodebin dem
    Encoder als Eingang vorschreibt. Nur der 360-Export setzt ihn - siehe
    _profil_bauen. Ohne ihn ist das Profil genau das von vor 7.02.
    """
    hw = (hw_encode or "none").lower()
    if hw and hw != "none":
        # KEIN stiller Rueckfall auf die CPU. Wer im Setup eine GPU einstellt,
        # will mit der GPU kodieren - sonst haette er CPU eingestellt. Dass
        # das Element hier fehlt, kann nach dem Umbau der Erkennung (die jetzt
        # wirklich exportiert) nur noch heissen, dass sich am Rechner etwas
        # geaendert hat: Karte ausgebaut, Treiber weg, GStreamer-Paket
        # entfernt. Dann ist eine klare Meldung richtig und ein halb so
        # schneller Export hinter dem Ruecken des Anwenders falsch.
        eintrag = _HW_ENCODER.get(hw)
        if eintrag is None:
            raise GesRenderError(
                f"Unknown GPU encoder setting '{hw_encode}'. Nothing was "
                f"encoded. Please choose the encoder again in the encoder "
                f"setup.")
        if not _element_da(eintrag[0]):
            raise GesRenderError(
                f"The GPU encoder set in the encoder setup ({hw_encode}, "
                f"GStreamer element {eintrag[0]}) is not available on this "
                f"computer any more. Nothing was encoded - the export does "
                f"NOT silently fall back to the CPU. Check graphics card and "
                f"driver, or press \"Detect HW\" in the encoder setup and "
                f"pick an encoder that is offered there.")
        element, caps = eintrag
        return _profil_bauen(element, caps,
                             _gpu_eigenschaften(element, crf, preset,
                                                bitrate_mbps),
                             log, audio, eingangsformat)

    element, caps = _CPU_ENCODER.get((encoder or "libx265").lower(),
                                     ("x265enc", _H265))
    if not _element_da(element):
        raise GesRenderError(
            f"Encoder {element} is missing. On Linux: "
            f"sudo apt install gstreamer1.0-plugins-ugly")
    return _profil_bauen(element, caps,
                         _cpu_eigenschaften(element, crf, preset), log, audio,
                         eingangsformat)


# Ein Deckel, der praktisch nie greift. x264enc benutzt seine
# "bitrate"-Eigenschaft auch im Qualitaetsmodus als harte Obergrenze, und die
# Vorgabe von 2048 kbit/s schneidet jede bessere Einstellung ab. Der
# ffmpeg-Weg setzt fuer die CPU gar keine Obergrenze (die Bitrate aus den
# Einstellungen gilt dort nur fuer die GPU), deshalb wird sie hier aus dem Weg
# geraeumt statt uebernommen.
_X264_KEIN_DECKEL = 200000      # kbit/s


def _cpu_eigenschaften(element, crf, preset):
    """CRF und Preset wie auf der ffmpeg-Kommandozeile.

    Die beiden Encoder wollen das auf verschiedenen Wegen hoeren - gemessen an
    4 s echtem Material in 1280x720:

        x265enc:  "option-string=crf=N" wirkt (crf 18 gegen 35 ergab
                  11,54 gegen 0,59 Mb/s).

        x264enc:  "option-string" wird von den Rate-Einstellungen wieder
                  ueberschrieben und bleibt wirkungslos (crf 23 ergab
                  1,64 Mb/s, also die Vorgabe). Richtig ist "pass=qual" mit
                  "quantizer", UND die Bitratengrenze muss aus dem Weg -
                  sonst deckelt sie bei 2048 kbit/s:

                      crf   x264enc     ffmpeg libx264
                       15   36,63 Mb/s    32,70 Mb/s
                       23   13,91 Mb/s    11,32 Mb/s
                       30    4,23 Mb/s     3,44 Mb/s

    Ohne diese Unterscheidung liefen alle CPU-Exporte mit Container x264 in
    2048 kbit/s statt in der eingestellten Qualitaet.
    """
    werte = {}
    if element == "x264enc":
        if crf is not None:
            werte["pass"] = 5                    # Constant Quality = CRF
            werte["quantizer"] = int(crf)
            werte["bitrate"] = _X264_KEIN_DECKEL
    elif crf is not None:
        werte["option-string"] = f"crf={int(crf)}"
    if preset and str(preset).lower() in _SPEED_PRESET:
        werte["speed-preset"] = str(preset).lower()
    return werte


# "Off" im Bitrate-Feld des Encoder Setup (gespeichert als 0): kein Deckel,
# nur die Qualitaet aus dem CRF-Feld zaehlt.
#
# NVENC kennt keinen Qualitaetsmodus ohne Bitrate. Setzt man keine, nimmt der
# Treiber still seine eigene Vorgabe - am 28.09.2026 gemessen (nvh265enc,
# 2560x1440, const-quality 22, zwei verschiedene Stellen): beide Male
# 21,6 Mb/s, obwohl die Stufe dort 57-62 Mb/s braucht. "Off" setzt deshalb
# eine Grenze, die praktisch nicht greift - derselbe Weg wie
# _X264_KEIN_DECKEL, nur wegen des Levels niedriger (siehe unten). Gleich
# mitgemessen: Grenze 60, 150 und 200 Mb/s ergaben 57,0 / 57,1 / 57,1 Mb/s.
#
# Hoeher als 75 Mb/s darf die Grenze nicht sein: NVENC waehlt das Level im
# Datenstrom nach ihr, und ein Level vorgeben laesst sich an nvh26xenc nicht
# (die Ausgabe kennt nur "profile"; level=5.1 in den Caps bricht die
# Verhandlung ab). Gemessen am 28.09.2026 in 2560x1440 und 3840x2160:
# bis 75 -> Level 5.1, 80-100 -> 5.2, ab 120 -> 6.1. Level 5.1 spielt jedes
# Geraet ab, das HEVC in 4K kann; hoehere Level lehnen manche ab.
# In 2K greift die Grenze nur an den allerschwersten Stellen bei sehr hoher
# Qualitaet (Stufe 22: 57-62 Mb/s gebraucht).
_NVENC_KEIN_DECKEL = 75000      # kbit/s


def _gpu_eigenschaften(element, crf, preset, bitrate_mbps):
    """Rate-Steuerung der Hersteller-Encoder aus CRF-Feld und Bitrate-Feld.

    bitrate_mbps 0 (oder leer) ist "Off": dann gilt nur die Qualitaet.

    NVIDIA - gemessen:
        rc-mode=Variable Bit Rate, const-quality=N ("const-quality" ist
        NVENCs targetQuality, genau ffmpegs -cq), bitrate/max-bitrate=X,
        vbv-buffer-size=2X. Also ein Qualitaetsziel UND ein Deckel; bei 35
        Mb/s greift der Deckel in 2K fast immer (28.09.2026: fertige
        Exporte lagen 90-98 % der Zeit daran).

        NICHT "Constant Quantization" mit qp-const nehmen: dabei ignoriert
        NVENC jede Bitratengrenze. Am 29.08.2026 so gemessen - aus 1,15 GB
        bei 35 Mb/s wurden 3,3 GB bei 107 Mb/s, bei gleicher Einstellung.

    Intel, AMD, VA-API - NICHT gemessen, es steht keine solche Hardware zur
    Verfuegung. Gebaut nach der GStreamer-Dokumentation; jeder Name unten ist
    in beiden ausgelieferten Staenden nachgesehen: im Windows-Bundle 1.28.6
    (gstqsv.dll, gstamfcodec.dll) und in GStreamer 1.24.2 unter Ubuntu 24.04
    (libgstqsv.so, libgstva.so). Die Modi werden beim Namen gesetzt, nicht
    als Zahl; ein unbekannter Name landet ueber _eigenschaften_setzen() im
    Log, statt still etwas anderes zu tun. Bis zum 28.09.2026 bekamen diese
    drei nur die Bitrate - das CRF-Feld kam nie an, und VA-API lief in
    seiner Vorgabe "cbr".

        qsvh26x   mit Bitrate: rate-control=qvbr ("VBR with CQP"),
                  qvbr-quality=N, bitrate/max-bitrate=X - wie NVIDIA.
                  Off: rate-control=icq ("Intelligent CQP"), icq-quality=N.
        amfh26x   Das Element kennt keinen Qualitaetsmodus mit Deckel, nur
                  cqp, lcvbr, vbr, cbr. Mit Bitrate: rate-control=vbr
                  ("Peak Constrained VBR"), bitrate/max-bitrate=X - das
                  CRF-Feld bleibt dann wirkungslos.
                  Off: rate-control=cqp, qp-i/qp-p=N.
        vah26x    Wie AMD: icq und qvbr gibt es erst in neueren GStreamern
                  und nur mit passendem Treiber, 1.24 hat sie nicht. Mit
                  Bitrate: rate-control=vbr, bitrate=X (Mittelwert; die
                  Spitzen regelt target-percentage, Vorgabe 66 %). Eine
                  Eigenschaft "max-bitrate" hat vah26xenc nicht.
                  Off: rate-control=cqp, qpi/qpp/qpb=N.

    Level im Datenstrom. Keines der Elemente laesst es sich vorgeben (die
    Ausgabe-Caps kennen nur "profile"). Wer es bestimmt - nachgesehen im
    GStreamer-Quelltext 1.28 und in den Hersteller-Dokumentationen:
        nvh26x    der Treiber, nach der Bitratengrenze; deshalb
                  _NVENC_KEIN_DECKEL. Gemessen, HEVC und H.264, 2K und 4K.
        vah26x    GStreamer selbst (_h265_calculate_tier_level bzw.
                  _calculate_level): aus Bildgroesse und Bildrate, bei H.264
                  zusaetzlich aus einer gesetzten Bitrate. Mit cqp faellt
                  die Bitrate weg - das Level wird also nie hoeher als mit
                  Bitrate. HEVC 2K30/4K30 = 5.0, 4K60 = 5.1.
        qsvh26x   die Intel-Laufzeit: CodecLevel bleibt unbestimmt, laut
                  oneVPL "from other sources, such as resolution and bitrate".
        amfh26x   die AMF-Laufzeit, feste Vorgabe unabhaengig von allem hier:
                  HEVC 5.2, H.264 4.2 (AMF_Video_Encode_HEVC_API.md /
                  AMF_Video_Encode_API.md). Galt schon vor "Off" genauso.

    Die Stufen der Hersteller sind nicht gleich geeicht: dieselbe Zahl gibt
    bei NVIDIA, Intel und AMD nicht dieselbe Bildqualitaet. Kleiner ist
    ueberall besser; den passenden Wert muss man auf seiner Karte ausprobieren.

    Die Presetnamen der Hersteller-Encoder unterscheiden sich von denen der
    CPU-Encoder, deshalb wird das Preset hier nicht durchgereicht.
    """
    werte = {}
    kbit = int(bitrate_mbps) * 1000 if bitrate_mbps else 0
    qualitaet = None if crf is None else max(0, min(51, int(crf)))

    if element.startswith("nvh26"):
        if qualitaet is not None:
            werte["rc-mode"] = 3            # Variable Bit Rate = vbr_hq
            werte["const-quality"] = float(qualitaet)
            if not kbit:
                kbit = _NVENC_KEIN_DECKEL
        if kbit:
            werte["bitrate"] = kbit
            werte["max-bitrate"] = kbit
            werte["vbv-buffer-size"] = kbit * 2
        return werte

    if element.startswith("qsvh26"):
        if kbit:
            if qualitaet is not None:
                werte["rate-control"] = "qvbr"
                werte["qvbr-quality"] = qualitaet
            werte["bitrate"] = kbit
            werte["max-bitrate"] = kbit
        elif qualitaet is not None:
            werte["rate-control"] = "icq"
            werte["icq-quality"] = qualitaet
        return werte

    if element.startswith("amfh26"):
        if kbit:
            werte["rate-control"] = "vbr"
            werte["bitrate"] = kbit
            werte["max-bitrate"] = kbit
        elif qualitaet is not None:
            werte["rate-control"] = "cqp"
            werte["qp-i"] = qualitaet
            werte["qp-p"] = qualitaet
        return werte

    if element.startswith("vah26"):
        if kbit:
            werte["rate-control"] = "vbr"
            werte["bitrate"] = kbit
        elif qualitaet is not None:
            werte["rate-control"] = "cqp"
            werte["qpi"] = qualitaet
            werte["qpp"] = qualitaet
            werte["qpb"] = qualitaet
        return werte

    # Unbekanntes Element: nur der Deckel, den alle kennen.
    if kbit:
        werte["bitrate"] = kbit
    return werte


def _anmelden(element, log):
    """Den Encoder zur Auswahl zulassen, bevor wir ihn uebergeben.

    Bei ffmpeg genuegte "-c:v h264_vaapi": der Name IST die Auswahl. GES geht
    einen Schritt mehr - wir uebergeben ein Encoding-Profil, und encodebin
    sucht sich das Element selbst aus der Registry. Dabei nimmt es nur
    Elemente ab Rank "marginal" (64). Wer darunter liegt, wird nicht
    genommen, auch wenn wir seinen Namen ausdruecklich nennen; das Profil
    wird dann komplett zurueckgewiesen und es laeuft kein einziges Bild.

    Die GPU-Encoder des va-Plugins sind ab Werk mit Rank 0 eingetragen -
    Absicht der Entwickler, damit keine Software ungefragt die Grafikkarte
    belegt (Victor Jaquez, Igalia, zum Release 1.20: "GstVA elements are
    ranked NONE"). Auf diesem Rechner steht es genauso um d3d12h264enc,
    nvd3d11h264enc und nvautogpuh264enc. Es ist also kein Einzelfall und
    keine Frage der GStreamer-Version.

    Hier wird deshalb nachgeholt, was bei ffmpeg im "-c:v" schon enthalten
    war: der eingestellte Encoder wird zur Auswahl zugelassen. Nur er, nur im
    laufenden Programm, nichts wird gespeichert. Am Kodieren aendert es nichts
    - am 03.09.2026 auf nvh264enc gemessen: mit kuenstlichem Rank 0 bricht der
    Export ab, mit dieser Anmeldung kommt dieselbe Datei heraus wie mit dem
    Originalrang, auf das Byte genau (42815 Bytes).
    """
    fabrik = Gst.ElementFactory.find(element)
    if fabrik is None:
        return
    rank = int(fabrik.get_rank())
    if rank < int(Gst.Rank.MARGINAL):
        log(f"[GES] {element}: rank {rank} is below marginal "
            f"({int(Gst.Rank.MARGINAL)}), raising it - encodebin ignores "
            f"lower ranks")
        fabrik.set_rank(Gst.Rank.MARGINAL)


def _eigenschaften_setzen(profil, element, eigenschaften, log):
    """Elementeigenschaften an ein Teilprofil haengen.

    Die Werte laufen erst durch ein Probe-Element. Grund: "speed-preset"
    ist eine Aufzaehlung, und ein Text wird dafuer abgelehnt ("unable to set
    property 'speed-preset' ... from value of type 'gchararray'"). Setzt man
    ihn am Element, uebernimmt PyGObject die Umwandlung, und der
    zurueckgelesene Wert hat den richtigen Typ. Ausserdem faellt so gleich
    auf, wenn eine Eigenschaft gar nicht existiert - dann steht es im Log
    statt spaeter still danebenzugehen.
    """
    if not eigenschaften:
        log(f"[GES] Encoder: {element}")
        return
    probe = Gst.ElementFactory.make(element, None)
    struktur = Gst.Structure.new_empty("element-properties")
    for name, wert in eigenschaften.items():
        try:
            probe.set_property(name, wert)
            struktur.set_value(name, probe.get_property(name))
        except Exception as exc:
            log(f"[GES] {element}: {name}={wert} not set ({exc})")
    profil.set_element_properties(struktur)
    log(f"[GES] Encoder: {element} ({struktur.to_string()})")


def _audio_profil(kbps, log):
    """Das Teilprofil der Tonspur: AAC ueber den ersten vorhandenen
    Encoder aus _AAC_ENCODER, mit der Bitrate aus dem Encoder Setup."""
    element = next((e for e in _AAC_ENCODER if _element_da(e)), None)
    if element is None:
        raise GesRenderError(
            "No AAC encoder found (" + ", ".join(_AAC_ENCODER) + "). "
            "Nothing was encoded. On Linux: sudo apt install "
            "gstreamer1.0-libav gstreamer1.0-plugins-bad - or switch "
            "audio off in the encoder setup.")
    _anmelden(element, log)
    profil = GstPbutils.EncodingAudioProfile.new(
        Gst.Caps.from_string(_AAC), None, None, 0)
    profil.set_preset_name(element)
    werte = {}
    if kbps:
        werte["bitrate"] = int(kbps) * 1000
    _eigenschaften_setzen(profil, element, werte, log)
    return profil


#: Eingangsformat des Encoders beim 360-EXPORT - und nur dort. Ohne das
#: blieb ein 360-Export mit NVENC stehen (12.09.2026, gemessen mit
#: GST_DEBUG): die 360-Kette liefert RGBA, nvh265enc nimmt das zunaechst an
#: und legt damit ein HEVC-Profil fest; bei der Neuverhandlung kurz danach
#: passt RGBA nicht mehr zu diesem Profil ("Returning EMPTY"), videoconvert
#: meldet "not negotiated", und die Pipeline steht ohne Fehler. x264/x265
#: nehmen kein RGBA, dort wandelte encodebin schon immer vorher. Mit der
#: Vorgabe wandelt es fuer jeden Encoder: NV12 fuer NVENC und die anderen
#: GPU-Encoder, I420 fuer x265enc, x264enc kann beides.
#:
#: Bewusst NICHT fuer alle Exporte: dort liefert der Decoder ohnehin 4:2:0,
#: und der Pfad soll genau der von vor 7.02 bleiben (Bernd, 12.09.2026:
#: "ich kann es mir nicht leisten, dass am Encoder etwas Grundlegendes
#: geaendert wird").
EINGANGSFORMAT_360 = "video/x-raw,format={ NV12, I420 }"


def _profil_bauen(element, video_caps, eigenschaften, log, audio=None,
                  eingangsformat=None):
    _anmelden(element, log)
    behaelter = GstPbutils.EncodingContainerProfile.new(
        "KVRouite", "MP4" if audio is not None else "MP4 without audio",
        Gst.Caps.from_string("video/quicktime,variant=iso"), None)
    video = GstPbutils.EncodingVideoProfile.new(
        Gst.Caps.from_string(video_caps), None, None, 0)
    video.set_preset_name(element)
    if eingangsformat:
        video.set_restriction(Gst.Caps.from_string(eingangsformat))
        log(f"[GES] Encoder input fixed to {eingangsformat} (360)")
    _eigenschaften_setzen(video, element, eigenschaften, log)
    behaelter.add_profile(video)

    if audio is not None:
        behaelter.add_profile(_audio_profil(audio, log))
    else:
        log("[GES] Audio: off")
    return behaelter


# ---------------------------------------------------------------------------
# Warum wurde das Profil abgelehnt?
# ---------------------------------------------------------------------------
# set_render_settings() liefert nur True oder False und sagt kein Wort dazu,
# woran es lag. Ein Anwender hat am 03.09.2026 genau dieses False gemeldet -
# mit vah264enc unter Linux - und aus der Meldung im Encoder-Fenster war
# nichts zu holen. Deshalb steht hier eine Diagnose, die im selben Fenster
# ausgegeben wird: derselbe Inhalt, den "gst-inspect-1.0" zeigen wuerde, nur
# aus unserer eigenen Registry. Das Terminalwerkzeug liegt unter Linux im
# Paket gstreamer1.0-tools, das wir gar nicht mitinstallieren lassen - darauf
# ist bei einem Fehlerbericht kein Verlass.
#
# GEMESSEN am 03.09.2026, GStreamer 1.28.6, ohne jede GPU: encodebin sucht
# seine Encoder ueber die Registry und uebergeht dabei alles unterhalb von
# Rank "marginal" (64). Mit von Hand gesetztem Rank:
#
#     Encoder        Rank original    Rank 0        Rank 64
#     x264enc        256  -> ok       abgelehnt     ok
#     openh264enc     64  -> ok       abgelehnt     ok
#     x265enc        256  -> ok       abgelehnt     ok
#
# "abgelehnt" ist dabei wortgleich das, was der Anwender gemeldet hat. Ein
# Element mit Rank 0 laesst sich also anlegen und in einer von Hand gebauten
# Pipeline betreiben - core/hardware_detect.can_encode_with_gst nennt es beim
# Namen und meldet "laeuft" -, waehrend der Export daran scheitert. Genau
# diese Luecke steht zwischen unserem Erkennungslauf und dem Export.

def _factories(typ, caps):
    alle = Gst.ElementFactory.list_get_elements(typ, Gst.Rank.NONE)
    return Gst.ElementFactory.list_filter(alle, caps, Gst.PadDirection.SRC,
                                          False)


def _diagnose(profil, uri, log):
    """Die drei Voraussetzungen einzeln nachsehen: Senke, Muxer, Encoder.

    Rueckgabe: ein kurzer Grund in einem Satz, oder None wenn sich keiner
    feststellen liess. Der Satz wandert in die Fehlermeldung - damit steht der
    Grund auch dort, wo nur eine Zeile Platz hat (Erkennungslauf, Protokoll).
    """
    grund = None
    log("[GES] --- why the render settings were rejected ---")
    log(f"[GES] {Gst.version_string()}")

    try:
        senke = Gst.Element.make_from_uri(Gst.URIType.SINK, uri, None)
    except Exception as exc:
        senke = None
        grund = f"no sink for {uri} ({exc})"
        log(f"[GES] target sink: none ({exc})")
    if senke is not None:
        log(f"[GES] target sink: {senke.get_factory().get_name()}  ({uri})")

    caps = profil.get_format()
    muxer = _factories(Gst.ELEMENT_FACTORY_TYPE_MUXER, caps)
    if not muxer:
        grund = f"no muxer for {caps.to_string()}"
    log(f"[GES] muxer for {caps.to_string()}: "
        + (", ".join(f"{f.get_name()} (rank {int(f.get_rank())})"
                     for f in muxer) if muxer else "NONE FOUND"))

    for teil in profil.get_profiles():
        caps = teil.get_format()
        gewuenscht = teil.get_preset_name()
        kandidaten = _factories(Gst.ELEMENT_FACTORY_TYPE_ENCODER, caps)
        log(f"[GES] encoders for {caps.to_string()} "
            f"(encodebin needs rank >= {int(Gst.Rank.MARGINAL)}):")
        for f in kandidaten:
            marke = " <-- selected" if f.get_name() == gewuenscht else ""
            log(f"[GES]     {f.get_name():<24} rank {int(f.get_rank()):>3}"
                f"{marke}")

        if not gewuenscht:
            continue
        eigen = [f for f in kandidaten if f.get_name() == gewuenscht]
        if not eigen:
            grund = (f"{gewuenscht} cannot produce {caps.to_string()}, "
                     f"or its plugin is missing")
            log(f"[GES] {gewuenscht} is not in that list - it cannot produce "
                f"{caps.to_string()}, or the plugin is missing.")
        elif int(eigen[0].get_rank()) < int(Gst.Rank.MARGINAL):
            grund = (f"{gewuenscht} has rank {int(eigen[0].get_rank())}, "
                     f"encodebin only uses elements from rank "
                     f"{int(Gst.Rank.MARGINAL)} upwards")
            log(f"[GES] {gewuenscht} has rank {int(eigen[0].get_rank())}. "
                f"encodebin only considers elements from rank "
                f"{int(Gst.Rank.MARGINAL)} upwards, so it never sees this "
                f"encoder - even though the element itself works. THIS is "
                f"the reason.")
        else:
            log(f"[GES] {gewuenscht} has rank {int(eigen[0].get_rank())}, so "
                f"the rank is not the problem - the reason is above or in the "
                f"element properties.")
    log("[GES] --- end of diagnosis ---")
    return grund


# ---------------------------------------------------------------------------
# Rendern
# ---------------------------------------------------------------------------

def _rendern(timeline, profil, ziel, gesamt_ns, log, abbruch=None):
    """Rendert die Timeline nach 'ziel'.

    abbruch: optionale Funktion ohne Argumente. Sie wird bei jedem Durchlauf
    der Warteschleife gerufen (alle 200 ms); liefert sie True, wird die
    Pipeline angehalten und GesRenderAbgebrochen ausgeloest. Bis 6.11 gab es
    keinen Weg, einen laufenden Export anzuhalten - "Close" schloss nur das
    Fenster, der Encoder rechnete weiter, bis der Rechner wieder frei war.
    """
    pipeline = GES.Pipeline()
    pipeline.set_timeline(timeline)
    uri = GLib.filename_to_uri(os.path.abspath(ziel), None)
    if not pipeline.set_render_settings(uri, profil):
        grund = _diagnose(profil, uri, log)
        raise GesRenderError("Render settings were rejected"
                             + (f": {grund}" if grund else ""))
    if not pipeline.set_mode(GES.PipelineFlags.RENDER):
        raise GesRenderError("Render mode could not be set")

    if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
        raise GesRenderError("Pipeline did not start")

    bus = pipeline.get_bus()
    begonnen = time.time()
    zuletzt = -1
    fehler = None
    abgebrochen = False
    frist = None
    try:
        while True:
            msg = bus.timed_pop_filtered(
                200 * Gst.MSECOND,
                Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is not None:
                if msg.type == Gst.MessageType.ERROR:
                    err, dbg = msg.parse_error()
                    fehler = f"{err.message} ({dbg})"
                break

            if abgebrochen:
                # Auf das EOS warten, das der Abbruch geschickt hat. Die
                # Pipeline laeuft damit geordnet leer; ein hartes NULL mitten
                # im Rendern liess GStreamer am 07.09.2026 im Videokonverter
                # abstuerzen (gst_parallelized_task_runner_run: task != NULL).
                if time.time() > frist:
                    log("[GES] Pipeline did not drain in time, forcing stop")
                    break
                continue

            if abbruch is not None and abbruch():
                abgebrochen = True
                log("[GES] Export stopped by user, draining the pipeline...")
                pipeline.send_event(Gst.Event.new_eos())
                frist = time.time() + 10.0
                continue

            ok, pos = pipeline.query_position(Gst.Format.TIME)
            if ok and gesamt_ns > 0:
                prozent = min(100, int(pos * 100 / gesamt_ns))
                if prozent != zuletzt:
                    zuletzt = prozent
                    vergangen = time.time() - begonnen
                    rest = (vergangen * (100 - prozent) / prozent) if prozent else 0
                    log(f"[GES] {prozent:3d}%  {pos / NS:8.2f}s / "
                        f"{gesamt_ns / NS:.2f}s   approx. {rest:5.0f}s left")
    finally:
        pipeline.set_state(Gst.State.NULL)
        pipeline.get_state(5 * Gst.SECOND)

    if abgebrochen:
        raise GesRenderAbgebrochen("Export stopped by user")
    if fehler:
        raise GesRenderError(fehler)
    log(f"[GES] Done in {time.time() - begonnen:.1f}s")


# ---------------------------------------------------------------------------
# Probelauf fuer die Hardware-Erkennung
# ---------------------------------------------------------------------------
# "Detect HW" muss denselben Weg gehen wie der Export, sonst kann das Setup
# einen Encoder anbieten, der beim Export nicht benutzbar ist.
#
# Zu ffmpeg-Zeiten war das von selbst gegeben: dort waehlt man einen Encoder
# mit "-c:v h264_nvenc", und mehr als diesen einen Weg gibt es nicht - Test und
# Export konnten gar nicht auseinanderlaufen. Der erste GES-Erkennungslauf
# (core/hardware_detect.can_encode_with_gst) hat zwar wirklich kodiert, aber
# ueber eine von Hand gebaute Pipeline, in der das Element beim Namen gerufen
# wird. Der Export uebergibt stattdessen ein Encoding-Profil an encodebin, und
# encodebin sucht sich das Element selbst aus der Registry. Ein Encoder, der
# dort nicht zur Auswahl zugelassen ist, besteht den Test und faellt beim
# Export durch - am 03.09.2026 gemeldet mit vah264enc unter Linux.
#
# Deshalb kodiert der Probelauf hier ueber _profil() und _rendern(), also durch
# dieselben zwei Funktionen wie jeder Export, in dieselbe Art Zieldatei. Was
# hier durchlaeuft, laeuft auch im Export durch.
#
# Als Material dient ein GES-Testclip (das eingebaute Farbmuster), damit keine
# Quelldatei noetig ist. Gemessen am 03.09.2026: 0,1 s je Encoder.

PROBE_SEKUNDEN = 0.5
PROBE_BREITE = 320
PROBE_HOEHE = 240
PROBE_FPS = 30


def probelauf(hw_encode, encoder="libx264"):
    """Ein halbe Sekunde wirklich ausgeben - auf dem Weg des Exports.

    hw_encode ist die Kennung aus der JSON ("nvidia_h264", "vaapi_h264", ...)
    oder "none" fuer den CPU-Encoder.

    Rueckgabe: (True, "", protokoll) oder (False, grund, protokoll).
    protokoll sind die Zeilen, die der Export ins Encoder-Fenster schreiben
    wuerde - bei einem Fehlschlag steht dort die Diagnose.
    """
    _lade_gst()
    zeilen = []
    dauer_ns = int(PROBE_SEKUNDEN * NS)
    ziel = os.path.join(tempfile.gettempdir(),
                        "kvrouite_probe_%d.mp4" % os.getpid())
    try:
        timeline = GES.Timeline.new_audio_video()
        for track in timeline.get_tracks():
            if track.get_property("track-type") == GES.TrackType.VIDEO:
                track.set_restriction_caps(Gst.Caps.from_string(
                    f"video/x-raw,width={PROBE_BREITE},height={PROBE_HOEHE},"
                    f"framerate={PROBE_FPS}/1"))
        clip = GES.TestClip.new()
        clip.set_start(0)
        clip.set_duration(dauer_ns)
        if not timeline.append_layer().add_clip(clip):
            return False, "test clip could not be inserted", zeilen

        # Fehlt das Element ueberhaupt, sagt das schon _profil() - aber mit
        # einem Satz, der fuer das Encoder-Fenster geschrieben ist. Im
        # Erkennungsprotokoll stehen acht Zeilen untereinander, da genuegt der
        # kurze Befund. Das Urteil ist dasselbe: geht nicht.
        eintrag = _HW_ENCODER.get((hw_encode or "none").lower())
        if eintrag is not None and not _element_da(eintrag[0]):
            return False, "%s is not installed" % eintrag[0], zeilen

        # Fuer die GPU ohne Qualitaet und ohne Bitrate: dann setzt
        # _gpu_eigenschaften() nichts, und das Element laeuft mit seinen
        # Vorgaben. Bitrate 0 allein hiesse seit dem 28.09.2026 "Off" und
        # wuerde bei Intel/AMD/VA-API die Modi icq bzw. cqp pruefen - kann
        # eine aeltere Karte die nicht, fiele ihr Encoder aus der Liste,
        # obwohl er mit Bitrate exportieren kann.
        crf = None if (hw_encode or "none").lower() != "none" else 28
        profil = _profil(encoder, hw_encode, crf, None, 0, zeilen.append)

        _rendern(timeline, profil, ziel, dauer_ns, zeilen.append)
    except Exception as exc:
        return False, str(exc), zeilen

    groesse = os.path.getsize(ziel) if os.path.isfile(ziel) else 0
    try:
        os.remove(ziel)
    except OSError:
        pass
    if groesse < 1000:
        return False, "file stayed empty (%d bytes)" % groesse, zeilen
    return True, "", zeilen


def _zehner_fortschritt(log, marke, pfad, was):
    """Eine Fortschrittsmeldung je volle zehn Prozent ins Protokoll."""
    zuletzt = [-1]

    def fortschritt(prozent):
        if prozent // 10 != zuletzt[0]:
            zuletzt[0] = prozent // 10
            log(f"{marke} {os.path.basename(pfad)}: {was} {prozent:3d}%")
    return fortschritt


# ---------------------------------------------------------------------------
# Einstieg - gleiche Signatur wie xfade_main()
# ---------------------------------------------------------------------------

def ges_xfade_main(cfg_path, abbruch=None):
    """Der Export. abbruch: siehe _rendern(); bei Abbruch wird die
    angefangene Zieldatei geloescht und GesRenderAbgebrochen weitergereicht."""
    _lade_gst()

    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    videos = cfg["videos"]
    skip_list = cfg.get("skip_instructions", [])
    overlay_list = cfg.get("overlay_instructions", [])
    # Merge-Fades an Dateigrenzen: [[naht_s, laenge_s], ...]. Aeltere
    # Konfigurationen kennen den Schluessel nicht - dann gibt es keine.
    merge_fades = cfg.get("merge_fades", []) or []
    final_out = cfg["final_output"]
    encoder = cfg.get("encoder", "libx265")
    hw_encode = cfg.get("hardware_encode", "none")
    crf = cfg.get("crf", 23)
    fps = cfg.get("fps", 30)
    breite = cfg.get("width", None)
    preset = cfg.get("preset", None)
    view360_cfg = cfg.get("view360") or {}
    bitrate_mbps = QSettings("KVRouite", "KVRouite").value(
        "encoder/bitrate_mbps", 20, type=int)
    # Tonspur (seit 7.0): "audio" wahr/falsch, "audio_kbps" die AAC-Bitrate.
    # Aeltere Konfigurationen kennen die Schluessel nicht - dann ohne Ton,
    # wie bis 6.14.
    audio_kbps = int(cfg.get("audio_kbps", 128) or 128) if cfg.get("audio") else None
    # Export2GoPro mit Geschwindigkeit (ab 7.08): Faktor > 1 beschleunigt
    # das fertige Bild, siehe _beschleunigen(). Ton gibt es dann keinen.
    faktor = max(1.0, float(cfg.get("speed", 1.0) or 1.0))
    if faktor > 1.0:
        audio_kbps = None

    log = print
    log("[GES] Render engine: GStreamer Editing Services (second path)")
    log(f"[GES] Target: {final_out}")

    quellen = _Quellen(videos)
    q_breite, q_hoehe, q_num, q_den = quellen.masse()
    log(f"[GES] Source: {len(videos)} file(s), "
        f"{quellen.gesamt_ns / NS:.6f}s, {q_breite}x{q_hoehe} @ "
        f"{q_num}/{q_den}")
    if audio_kbps is not None:
        ohne = quellen.ohne_ton()
        log(f"[GES] Audio: AAC {audio_kbps} kbit/s"
            + (f" - {len(ohne)} source file(s) without an audio track "
               f"(silent there): " + ", ".join(os.path.basename(p) for p in ohne)
               if ohne else ""))

    # Zielgroesse wie ffmpegs "scale=BREITE:-2": Seitenverhaeltnis halten,
    # Hoehe auf eine gerade Zahl bringen.
    #
    # Bei 360 gilt das NICHT: das 2:1-Format der Quelle ist dort die Kugel und
    # kein Bildformat. Herauskommen soll ein normales 16:9-Video mit dem
    # eingestellten Blickwinkel - ohne diese Ausnahme rendert der Export
    # weiter das verzerrte Equirect-Bild.
    ist_360 = bool(view360_cfg and view360_cfg.get("enabled"))
    if breite:
        breite = int(breite)
        if ist_360:
            hoehe = view360.ziel_hoehe(breite)
        else:
            hoehe = int(round(q_hoehe * breite / float(q_breite)))
            if hoehe % 2:
                hoehe += 1
    elif ist_360:
        breite, hoehe = q_breite, view360.ziel_hoehe(q_breite)
    else:
        breite, hoehe = q_breite, q_hoehe

    # Die Rate kommt als BRUCH herein ("30000/1001") und wird auch so
    # weiterverwendet. Ein gerundetes 29.97 waere nach vier Minuten schon ein
    # Bild daneben. Fehlt die Angabe, laeuft die Ausgabe mit der Rate der
    # Quelle - dann ist jedes Ausgabebild genau ein Quellbild.
    if fps:
        from core.framerate import parsen
        fps_n, fps_d = parsen(fps, (q_num, q_den))
    else:
        fps_n, fps_d = q_num, q_den

    for eintrag in skip_list:
        s, e, v = float(eintrag[0]), float(eintrag[1]), float(eintrag[2])
        if v == -2:
            was = "trimmed away (video start)"
        elif v == -1:
            was = "trimmed away (video end)"
        elif v <= 0:
            was = "hard cut (no crossfade)"
        else:
            was = f"crossfade {v:.1f}s (centred on the cut)"
        log(f"[GES] Cut {s:.2f}s - {e:.2f}s: {was}")
    for eintrag in merge_fades:
        try:
            log(f"[GES] Merge-fade at file join {float(eintrag[0]):.2f}s: "
                f"{float(eintrag[1]):.1f}s, nothing is cut away")
        except (TypeError, ValueError, IndexError):
            log(f"[GES] Merge-fade entry not readable: {eintrag!r}")

    blicke = _blicke_liste(quellen, view360_cfg)
    kurve = None
    rolls = []
    if blicke:
        grund = view360.fehlgrund()
        if grund:
            raise GesRenderError(f"360 is switched on but does not work: {grund}")
        log(f"[GES] 360: {len(blicke)} source(s) are projected, "
            f"output {breite}x{hoehe}")
        # Blickverlauf (Keyframes): derselbe Abschnitt wie in der
        # Projektdatei. Fehlt er - aeltere Projekte -, gilt je Datei der
        # feste Blick, wie bis 7.01.
        kurve = blickverlauf.Blickverlauf.aus_liste(
            view360_cfg.get("keyframes")).einfrieren()
        # Horizontkorrektur je Video (Radiant), Reihenfolge der Videoliste.
        try:
            rolls = [float(r or 0.0) for r in (view360_cfg.get("rolls") or [])]
        except (TypeError, ValueError):
            rolls = []
        if any(rolls):
            log("[GES] 360 horizon tilt: "
                + ", ".join(f"{math.degrees(r):+.1f}°" for r in rolls))

    # Stimmen entfernen (core/stimme): je Quelldatei einmal die Tonspur
    # durch das Trennmodell - mit Zwischenspeicher - und die WAV ohne Stimme
    # als Ersatz-Tonspur anmelden. Ohne Tonspur im Export gibt es nichts
    # zu entfernen. Kommt VOR dem Verkehrsdaempfer: der faehrt dann die
    # WAV ab, nicht die Quelle.
    ersatz = {}
    if cfg.get("voice"):
        if audio_kbps is None:
            log("[VOICE] audio is off - nothing to remove")
        else:
            modell = str(cfg.get("voice_model") or stimme.VORGABE)
            if modell not in stimme.MODELLE:
                raise GesRenderError(f"Unknown voice model '{modell}'")
            ok, grund = stimme.verfuegbar(modell)
            if not ok:
                raise GesRenderError(
                    f"Voice removal is switched on but not available: {grund}. "
                    f"Nothing was encoded.")
            log(f"[VOICE] Model: {stimme.MODELLE[modell][1]}")
            # Nur die Bereiche, die die Timeline braucht (_ton_bereiche):
            # was weggeschnitten ist, wird weder ausgelesen noch getrennt.
            bereiche = _ton_bereiche(
                quellen, _stuecke_berechnen(skip_list, quellen.gesamt_ns / NS),
                stimme.RAND_S)
            # Sprechstellen ("voice_regions", je Datei [[von, bis], ...] in
            # Sekunden der Datei, aus dem Detektor oder von Hand): gibt es
            # welche, wird NUR dort getrennt - Schnittmenge mit den
            # gebrauchten Bereichen, mit Rand. Gibt es keine, bleibt es beim
            # ganzen behaltenen Material.
            stellen = cfg.get("voice_regions") or {}
            if any(stellen.values()):
                bereiche = _bereiche_beschraenken(bereiche, stellen, stimme.RAND_S)
                log(f"[VOICE] limited to the marked stretches: "
                    + ", ".join(f"{os.path.basename(p)} {len(b)}"
                                for p, b in bereiche.items()))
            for pfad in videos:
                if pfad in ersatz:
                    continue
                teile = bereiche.get(pfad)
                if not teile:
                    log(f"[VOICE] {os.path.basename(pfad)}: nothing to "
                        f"separate in it - skipped")
                    continue
                try:
                    # Kein eigener Fortschrittsruf: core/stimme schreibt
                    # seine Durchgaenge und Lebenszeichen selbst ins Protokoll.
                    liste = stimme.entfernen(pfad, modell, log, None, abbruch,
                                             bereiche=teile)
                except stimme.Abgebrochen:
                    raise GesRenderAbgebrochen("Export stopped by user")
                if liste:
                    ersatz[pfad] = liste
            quellen.ton_ersetzen(ersatz)

    # Verkehr daempfen (core/verkehr): je Quelldatei einmal die Tonspur
    # abfahren - mit Zwischenspeicher - und die Fundstellen mitgeben. Ohne
    # Tonspur im Export gibt es nichts zu daempfen.
    verkehr_cfg = None
    if cfg.get("traffic"):
        if audio_kbps is None:
            log("[TRAFFIC] audio is off - nothing to damp")
        else:
            daempfer = int(cfg.get("traffic_db", verkehr.DAEMPFER_VORGABE_DB)
                           or verkehr.DAEMPFER_VORGABE_DB)
            # Die Stellen setzt der Nutzer ("vehicle_regions": {pfad:
            # [[von, bis, fuellung], ...]} in Sekunden der Datei, Seite A des
            # Video-Controls) - kein Sucher, seit dem 10.09.2026 nacht.
            # Ohne Stellen wird nichts gedaempft.
            regionen = cfg.get("vehicle_regions") or {}
            analysen = {}
            gesamt = 0
            for pfad, (a_ns, b_ns) in zip(quellen.pfade, quellen.grenzen):
                liste = regionen.get(pfad) or []
                if not liste:
                    continue
                dauer_s = (b_ns - a_ns) / NS
                stellen = []
                for eintrag in liste:
                    try:
                        von, bis = float(eintrag[0]), float(eintrag[1])
                        art = str(eintrag[2]) if len(eintrag) > 2 else verkehr.FUELLUNG_VORGABE
                    except (TypeError, ValueError, IndexError):
                        continue
                    if bis - von < verkehr.RAHMEN_S:
                        continue
                    stellen.append(verkehr.stelle_von_hand(von, bis, art, dauer_s))
                gesamt += len(stellen)
                if pfad in ersatz:
                    # Der Ton kommt aus den Ersatz-WAVs des Voice Removers:
                    # die Stellen gelten dort in der Zeit der WAV; die
                    # Fuellung bleibt in der Zeit der Quelldatei, denn sie
                    # wird aus der Quelldatei geholt (_verkehr_setzen).
                    for w_von, w_bis, wav in ersatz[pfad]:
                        in_wav = []
                        for st in stellen:
                            if st["bis"] <= w_von or st["von"] >= w_bis:
                                continue
                            kopie = dict(st)
                            kopie["von"] = round(max(st["von"], w_von) - w_von, 3)
                            kopie["bis"] = round(min(st["bis"], w_bis) - w_von, 3)
                            in_wav.append(kopie)
                        analysen[wav] = {"ereignisse": in_wav}
                else:
                    analysen[pfad] = {"ereignisse": stellen}
                log(f"[TRAFFIC] {os.path.basename(pfad)}: {len(stellen)} vehicle "
                    f"stretch(es) marked")
            if gesamt == 0:
                log("[TRAFFIC] no vehicle stretches marked - nothing to damp")
            try:
                fuell_hz = int(cfg.get("traffic_fill_hz", verkehr.FUELL_TIEFPASS_VORGABE_HZ))
            except (TypeError, ValueError):
                fuell_hz = verkehr.FUELL_TIEFPASS_VORGABE_HZ
            if fuell_hz and fuell_hz < verkehr.FUELL_TIEFPASS_MIN_HZ:
                fuell_hz = verkehr.FUELL_TIEFPASS_MIN_HZ
            try:
                fuell_anteil = int(cfg.get("traffic_fill_pct", verkehr.FUELL_ANTEIL_VORGABE))
            except (TypeError, ValueError):
                fuell_anteil = verkehr.FUELL_ANTEIL_VORGABE
            verkehr_cfg = {"daempfer_db": daempfer, "analysen": analysen,
                           "fuell_hz": min(fuell_hz, verkehr.FUELL_TIEFPASS_MAX_HZ),
                           "fuell_anteil": max(0, min(100, fuell_anteil))}

    timeline, gesamt_ns = _timeline_bauen(quellen, skip_list, overlay_list,
                                          breite, hoehe, fps_n, fps_d, log,
                                          blicke, merge_fades, verkehr_cfg,
                                          kurve, rolls)
    if faktor > 1.0:
        gesamt_ns = _beschleunigen(timeline, faktor, log)
    profil = _profil(encoder, hw_encode, crf, preset, bitrate_mbps, log,
                     audio_kbps,
                     EINGANGSFORMAT_360 if ist_360 else None)

    ordner = os.path.dirname(os.path.abspath(final_out))
    if ordner and not os.path.isdir(ordner):
        os.makedirs(ordner, exist_ok=True)

    try:
        _rendern(timeline, profil, final_out, gesamt_ns, log, abbruch)
    except GesRenderAbgebrochen:
        # Eine halbe Datei ist keine: weg damit, sonst haelt jemand sie
        # fuer das Ergebnis.
        try:
            if os.path.isfile(final_out):
                os.remove(final_out)
                log(f"[GES] Incomplete file deleted: {final_out}")
        except OSError as exc:
            log(f"[GES] Incomplete file could not be deleted: {exc}")
        raise

    log(f"\n== DONE == Final video: {final_out}")
    return final_out
