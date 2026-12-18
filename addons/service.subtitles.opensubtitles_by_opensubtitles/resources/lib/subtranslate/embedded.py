# -*- coding: utf-8 -*-
"""Text subtitle tracks embedded in MKV and MP4 files, read only when it is quick.

Nothing is scanned: a track is offered only when the file gives the position of
each subtitle (MP4: the sample tables of the track; MKV: Cues entries for the
track, with their relative position in the cluster). Listing the tracks reads
the beginning of the file and its index (a few dozen KiB); extracting a track
reads one small piece per subtitle line.

``reader`` is any object with ``size`` (bytes) and ``read(offset, length)``.
Image subtitles (PGS, VobSub) are not text: they are never offered.
"""
import struct
import time
import zlib

from . import formats, languages, subtitle

MKV_TEXT_CODECS = {"S_TEXT/UTF8": "srt", "S_TEXT/ASCII": "srt", "S_TEXT/ASS": "ass", "S_TEXT/SSA": "ass",
                   "S_TEXT/WEBVTT": "vtt", "D_WEBVTT/SUBTITLES": "vtt"}
MP4_TEXT_FORMATS = {b"tx3g": "tx3g", b"wvtt": "vtt"}
HEAD_SIZE = 64 * 1024  # first read of a file
MAX_INDEX = 16 * 1024 * 1024  # an MKV Cues element or an MP4 moov box larger than this is not read
CACHE_BYTES = 4 * 1024 * 1024  # bytes kept by the region cache (0.40.5~beta2)
BATCH = 24  # pieces read and decoded at a time, then dropped (0.40.5~beta2: memory)
NEAR = 256 * 1024  # neighbouring lines of a cluster read in one request (a local file)
NEAR_STREAM = 64 * 1024  # the same for a stream: less memory and less download (0.40.5~beta2)
BLOCK_READ = 1024  # bytes read for one subtitle block (re-read in full when longer)
DEFAULT_DURATION = 3000  # ms, when a subtitle has no duration


class NotQuick(Exception):
    """The track cannot be read without scanning the file."""


class Track(object):
    def __init__(self, container, number, codec, language=None, name="", forced=False):
        self.container = container  # "mkv" or "mp4"
        self.number = number  # MKV TrackNumber / MP4 track_ID
        self.codec = codec  # "srt", "ass", "vtt" or "tx3g"
        self.language = language  # canonical code, or None
        self.name = name
        self.forced = forced
        self.entries = []  # positions of the subtitles (container specific)
        self.private = b""  # MKV CodecPrivate (ASS header)
        self.encodings = []  # MKV content compression: ("zlib", None) or ("strip", bytes)

    def __repr__(self):
        return "Track(%s #%s %s %s %r, %d entries)" % (self.container, self.number, self.codec, self.language,
                                                     self.name, len(self.entries))


class _Cache(object):
    """Reads of the same region are served once."""

    def __init__(self, reader):
        self.reader = reader
        self.size = reader.size
        self.chunks = {}

    def read(self, offset, length):
        offset, length = int(offset), int(length)
        if offset < 0 or offset >= self.size:
            return b""
        for (start, data) in self.chunks.items():
            if start <= offset and offset + length <= start + len(data):
                return data[offset - start:offset - start + length]
        data = self.reader.read(offset, min(length, self.size - offset))
        self.chunks[offset] = data
        # 0.40.5~beta2 (user request: memory): at most CACHE_BYTES kept (an MP4 index alone can be 16 MB)
        while len(self.chunks) > 1 and (len(self.chunks) > 64 or
                                        sum(len(d) for d in self.chunks.values()) > CACHE_BYTES):
            self.chunks.pop(next(iter(self.chunks)))
        return data


# -- public API ------------------------------------------------------------------------------------
def probe(reader):
    """Text subtitle tracks that can be read quickly (possibly empty)."""
    cache = _Cache(reader)
    head = cache.read(0, HEAD_SIZE)
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return _mkv_probe(cache, head)
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip"):
        return _mp4_probe(cache)
    return []


def extract(reader, track, should_stop=None, deadline=None, start_ms=None, end_ms=None, open_reader=None,
            workers=1, stats=None):
    """SRT text of ``track`` (from ``probe``), or of its lines between ``start_ms`` and ``end_ms``.

    Raises NotQuick when ``deadline`` (a ``time.time()`` value) is passed or ``should_stop()`` is true.
    With ``open_reader`` (a function returning a new reader) and ``workers`` > 1, the pieces are read
    over several connections at once (streaming: one HTTP request per piece). ``stats`` (a dict)
    receives the number of requests, the bytes read and the duration.
    """
    started = time.time()
    fetcher = _Fetcher(reader, open_reader, workers, should_stop, deadline)
    entries = [e for e in track.entries if _in_window(e, track, start_ms, end_ms)]
    if track.container == "mkv":
        cues = _mkv_extract(fetcher, track, entries)
    else:
        cues = _mp4_extract(fetcher, track, entries)
    cues = [c for c in cues if c.text.strip()]
    for i, cue in enumerate(cues, 1):
        cue.index = i
    if stats is not None:
        stats.update(requests=fetcher.requests, bytes=fetcher.bytes, seconds=round(time.time() - started, 2),
                     lines=len(cues))
    return subtitle.compose_srt(cues)


def index_cues(track):
    """2026-12-16 (user request): the lines of ``track`` known from the index alone (MKV Cues, MP4 sample tables):
    their start times on the whole video, without their text, nothing more read. Enough to compare timings
    (``sync.estimate`` only uses the start times)."""
    starts = {}
    for entry in track.entries:
        start = entry[2]
        if track.container == "mkv":
            end = start + (entry[3] or DEFAULT_DURATION)
        else:
            end = entry[3] if entry[3] > start else start + DEFAULT_DURATION
        starts.setdefault(start, end)
    return [subtitle.Cue(i, start, starts[start], "") for i, start in enumerate(sorted(starts), 1)]


def line_count(track, start_ms=None, end_ms=None):
    return len([e for e in track.entries if _in_window(e, track, start_ms, end_ms)])


def _in_window(entry, track, start_ms, end_ms):
    start = entry[2]
    return (start_ms is None or start >= start_ms) and (end_ms is None or start < end_ms)


class _Fetcher(object):
    """Reads a list of ``(offset, length)`` pieces, over several connections when possible."""

    def __init__(self, reader, open_reader, workers, should_stop, deadline):
        self.reader = reader
        self.open_reader = open_reader
        self.workers = max(1, int(workers or 1)) if open_reader is not None else 1
        self.should_stop = should_stop
        self.deadline = deadline
        self.requests = 0
        self.bytes = 0
        self.size = reader.size

    def one(self, offset, length):
        _check(self.should_stop, self.deadline)
        self.requests += 1
        data = self.reader.read(offset, min(length, max(0, self.size - offset)))
        self.bytes += len(data)
        return data

    def batches(self, pieces, size=None):
        """``{(offset, length): data}`` of ``size`` pieces at a time (0.40.5~beta2, user request: memory: the
        pieces of a whole track were all kept at once, tens of MB for a stream)."""
        pieces, size = sorted(set(pieces)), size or BATCH
        for i in range(0, len(pieces), size):
            yield self.many(pieces[i:i + size])

    def many(self, pieces):
        """``{(offset, length): data}`` of every piece."""
        pieces = sorted(set(pieces))
        if self.workers == 1 or len(pieces) < 2:
            return {piece: self.one(*piece) for piece in pieces}
        import threading

        results, errors, lock = {}, [], threading.Lock()
        queue = list(reversed(pieces))
        stop = []

        def work():
            reader = None
            try:
                reader = self.open_reader()
                while True:
                    with lock:
                        if not queue or stop or errors:
                            return
                        piece = queue.pop()
                    try:
                        _check(self.should_stop, self.deadline)
                    except NotQuick as err:
                        with lock:
                            errors.append(err)
                        return
                    data = reader.read(piece[0], min(piece[1], max(0, self.size - piece[0])))
                    with lock:
                        results[piece] = data
                        self.requests += 1
                        self.bytes += len(data)
            except Exception as err:  # connection refused...
                with lock:
                    errors.append(err)
            finally:
                if reader is not None and hasattr(reader, "close"):
                    reader.close()

        threads = [threading.Thread(target=work) for _ in range(min(self.workers, len(pieces)))]
        for thread in threads:
            thread.daemon = True
            thread.start()
        for thread in threads:
            thread.join()
        if errors and len(results) < len(pieces):
            if isinstance(errors[0], NotQuick):
                raise errors[0]
            # A connection failed: the rest is read on the main connection.
            for piece in pieces:
                if piece not in results:
                    results[piece] = self.one(*piece)
        return results


def _check(should_stop, deadline):
    if should_stop is not None and should_stop():
        raise NotQuick("stopped")
    if deadline is not None and time.time() > deadline:
        raise NotQuick("too slow")


# -- Matroska (EBML) -------------------------------------------------------------------------------
SEGMENT, SEEKHEAD, SEEK, SEEKID, SEEKPOS = 0x18538067, 0x114D9B74, 0x4DBB, 0x53AB, 0x53AC
INFO, TIMESCALE, TRACKS, CUES, CLUSTER = 0x1549A966, 0x2AD7B1, 0x1654AE6B, 0x1C53BB6B, 0x1F43B675
TRACKENTRY, TRACKNUMBER, TRACKTYPE, CODECID, CODECPRIVATE = 0xAE, 0xD7, 0x83, 0x86, 0x63A2
LANGUAGE, LANGUAGE_BCP47, NAME, FORCED = 0x22B59C, 0x22B59D, 0x536E, 0x55AA
ENCODINGS, ENCODING, COMPRESSION, COMP_ALGO, COMP_SETTINGS, ENCRYPTION = (0x6D80, 0x6240, 0x5034, 0x4254,
                                                                           0x4255, 0x5035)
CUEPOINT, CUETIME, CUEPOSITIONS, CUETRACK, CUECLUSTER, CUERELATIVE, CUEDURATION = (0xBB, 0xB3, 0xB7, 0xF7,
                                                                                  0xF1, 0xF0, 0xB2)
SIMPLEBLOCK, BLOCKGROUP, BLOCK, BLOCKDURATION = 0xA3, 0xA0, 0xA1, 0x9B
UNKNOWN = -1


def _vint(data, pos, keep_marker=False):
    """``(value, length)`` of an EBML variable-size integer at ``pos``."""
    if pos >= len(data):
        raise ValueError("truncated")
    first = data[pos]
    length = 1
    mask = 0x80
    while length <= 8 and not first & mask:
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(data):
        raise ValueError("bad vint")
    value = first if keep_marker else first & (mask - 1)
    all_ones = (first & (mask - 1)) == mask - 1
    for byte in data[pos + 1:pos + length]:
        value = (value << 8) | byte
        all_ones = all_ones and byte == 0xFF
    if not keep_marker and all_ones:
        return UNKNOWN, length
    return value, length


def _element(data, pos):
    """``(id, data_start, data_size)`` of the element at ``pos`` (``data_size`` may be UNKNOWN)."""
    eid, n = _vint(data, pos, keep_marker=True)
    size, m = _vint(data, pos + n)
    return eid, pos + n + m, size


def _children(data, start=0, end=None):
    end = len(data) if end is None else end
    pos = start
    while pos < end:
        try:
            eid, dstart, size = _element(data, pos)
        except ValueError:
            return
        if size == UNKNOWN:
            size = end - dstart
        yield eid, data[dstart:dstart + size]
        pos = dstart + size


def _uint(data):
    value = 0
    for byte in data:
        value = (value << 8) | byte
    return value


def _text(data):
    return data.split(b"\x00", 1)[0].decode("utf-8", "replace")


def _read_element(cache, offset, limit=MAX_INDEX):
    """Body of the element at ``offset`` of the file (read in full, ``limit`` bytes at most)."""
    head = cache.read(offset, 16)
    eid, dstart, size = _element(head, 0)
    if size == UNKNOWN or size > limit:
        raise NotQuick("element too large")
    return eid, cache.read(offset + dstart, size)


def _mkv_probe(cache, head):
    pos = 0
    eid, dstart, size = _element(head, pos)  # EBML header
    pos = dstart + size
    eid, segment_start, segment_size = _element(head, pos)
    if eid != SEGMENT:
        return []
    positions = {}
    # SeekHead: positions of the top-level elements, relative to the segment data.
    for eid, body in _children(head, segment_start, min(len(head), segment_start + 4096)):
        if eid == SEEKHEAD:
            for seek_id, seek in _children(body):
                if seek_id != SEEK:
                    continue
                fields = dict(_children(seek))
                if SEEKID in fields and SEEKPOS in fields:
                    positions.setdefault(_uint(fields[SEEKID]), _uint(fields[SEEKPOS]))
            break
    if TRACKS not in positions:
        # Without a SeekHead, only elements in the first read can be found (never a scan).
        for eid, body in _children(head, segment_start):
            if eid in (TRACKS, INFO, CUES):
                positions.setdefault(eid, None)
    try:
        tracks_body = _segment_element(cache, head, segment_start, positions, TRACKS)
        if tracks_body is None:
            return []
        tracks = _mkv_tracks(tracks_body)
        if not tracks:
            return []
        info = _segment_element(cache, head, segment_start, positions, INFO)
        scale = 1000000
        for eid, body in _children(info or b""):
            if eid == TIMESCALE:
                scale = _uint(body) or scale
        cues_body = _segment_element(cache, head, segment_start, positions, CUES)
    except (NotQuick, ValueError):
        return []
    if cues_body is None:
        return []
    by_number = {t.number: t for t in tracks}
    for eid, point in _children(cues_body):
        if eid != CUEPOINT:
            continue
        fields = list(_children(point))
        time_ms = 0
        for fid, body in fields:
            if fid == CUETIME:
                time_ms = _uint(body) * scale // 1000000
        for fid, body in fields:
            if fid != CUEPOSITIONS:
                continue
            pos_fields = dict(_children(body))
            track = by_number.get(_uint(pos_fields.get(CUETRACK, b"")))
            if track is None or CUECLUSTER not in pos_fields or CUERELATIVE not in pos_fields:
                continue
            duration = pos_fields.get(CUEDURATION)
            track.entries.append((segment_start + _uint(pos_fields[CUECLUSTER]), _uint(pos_fields[CUERELATIVE]),
                                  time_ms, _uint(duration) * scale // 1000000 if duration else None))
    for track in tracks:
        track.scale = scale
    return [t for t in tracks if t.entries]


def _segment_element(cache, head, segment_start, positions, wanted):
    if wanted not in positions:
        return None
    relative = positions[wanted]
    if relative is None:  # found in the first read
        for eid, body in _children(head, segment_start):
            if eid == wanted:
                return body
        return None
    eid, body = _read_element(cache, segment_start + relative)
    return body if eid == wanted else None


def _mkv_tracks(body):
    tracks = []
    for eid, entry in _children(body):
        if eid != TRACKENTRY:
            continue
        fields = {}
        for fid, value in _children(entry):
            fields.setdefault(fid, value)
        if _uint(fields.get(TRACKTYPE, b"")) != 0x11:
            continue
        codec = MKV_TEXT_CODECS.get(_text(fields.get(CODECID, b"")))
        if codec is None:
            continue  # image subtitles (PGS, VobSub) or unknown
        language = _text(fields.get(LANGUAGE_BCP47, b"")) or _text(fields.get(LANGUAGE, b"eng")) or "eng"
        track = Track("mkv", _uint(fields.get(TRACKNUMBER, b"")), codec, _language(language),
                      _text(fields.get(NAME, b"")), bool(_uint(fields.get(FORCED, b"\x00"))))
        track.private = fields.get(CODECPRIVATE, b"")
        try:
            track.encodings = _mkv_encodings(fields.get(ENCODINGS, b""))
        except NotQuick:
            continue  # encrypted
        tracks.append(track)
    return tracks


def _mkv_encodings(body):
    out = []
    for eid, encoding in _children(body):
        if eid != ENCODING:
            continue
        for fid, value in _children(encoding):
            if fid == ENCRYPTION:
                raise NotQuick("encrypted")
            if fid == COMPRESSION:
                comp = dict(_children(value))
                algo = _uint(comp.get(COMP_ALGO, b"\x00"))
                if algo == 0:
                    out.append(("zlib", None))
                elif algo == 3:
                    out.append(("strip", comp.get(COMP_SETTINGS, b"")))
                else:
                    raise NotQuick("unsupported compression")
    return out


def _decode_block(track, data):
    for kind, setting in reversed(track.encodings):
        data = zlib.decompress(data) if kind == "zlib" else setting + data
    return data


def _block_at(data, track):
    """``(payload, duration)`` of the SimpleBlock / BlockGroup of ``track`` at the start of ``data``, or
    None when it is not one (wrong guess of the position) and ``"short"`` when ``data`` is incomplete."""
    try:
        eid, dstart, size = _element(data, 0)
    except ValueError:
        return None
    if eid not in (SIMPLEBLOCK, BLOCKGROUP) or size == UNKNOWN:
        return None
    if dstart + size > len(data):
        return "short", dstart + size
    body = data[dstart:dstart + size]
    block, duration = None, None
    if eid == SIMPLEBLOCK:
        block = body
    else:
        for fid, value in _children(body):
            if fid == BLOCK:
                block = value
            elif fid == BLOCKDURATION:
                duration = _uint(value) * getattr(track, "scale", 1000000) // 1000000
    if block is None:
        return None
    try:
        number, n = _vint(block, 0)
    except ValueError:
        return None
    if number != track.number:
        return None
    return _decode_block(track, block[n + 3:]), duration  # timecode (2 bytes) + flags (1 byte)


def _mkv_extract(fetcher, track, entries):
    entries = sorted(entries)
    if not entries:
        return []
    # Clusters of a file have headers of the same length: read once, then checked on every block.
    eid, header_length, _ = _element(fetcher.one(entries[0][0], 16), 0)
    if eid != CLUSTER:
        raise NotQuick("not a cluster")
    by_cluster = {}
    for entry in entries:
        by_cluster.setdefault(entry[0], []).append(entry)
    plan = {}  # entry -> (piece, offset in piece)
    for cluster, items in by_cluster.items():
        offsets = sorted(cluster + header_length + e[1] for e in items)
        near = NEAR_STREAM if fetcher.workers > 1 else NEAR
        if offsets[-1] - offsets[0] < near:  # neighbouring lines: one request
            piece = (offsets[0], offsets[-1] - offsets[0] + BLOCK_READ)
            for e in items:
                plan[e] = (piece, cluster + header_length + e[1] - offsets[0])
        else:
            for e in items:
                plan[e] = ((cluster + header_length + e[1], BLOCK_READ), 0)
    lines, by_piece = [], {}
    for i, entry in enumerate(entries):
        by_piece.setdefault(plan[entry][0], []).append(i)
    for data in fetcher.batches(by_piece):  # 0.40.5~beta2: a few pieces at a time, then dropped
        for piece, chunk in data.items():
            for i in by_piece[piece]:
                at = plan[entries[i]][1]
                line = _mkv_line(fetcher, track, entries, i, chunk[at:], piece, at)
                if line is not None:
                    lines.append((i, line))
        del data
    return _to_cues(track, [line for _, line in sorted(lines)])


def _mkv_line(fetcher, track, entries, i, block, piece, at):
    """The line of entry ``i`` from the bytes read at its place: ``(start, end, text)`` or None."""
    cluster, relative, start, duration = entries[i]
    found = _block_at(block, track)
    if found is not None and found[0] == "short":
        found = _block_at(fetcher.one(piece[0] + at, found[1]), track)
    if found is None:
        # The guess was wrong for this cluster: its real header, then the block.
        eid, dstart, _ = _element(fetcher.one(cluster, 16), 0)
        if eid != CLUSTER:
            return None
        found = _block_at(fetcher.one(cluster + dstart + relative, BLOCK_READ), track)
        if found is None or found[0] == "short":
            return None
    payload, block_duration = found
    duration = duration if duration is not None else block_duration
    if duration is None:
        following = [e[2] for e in entries[i + 1:i + 2]]
        duration = min(DEFAULT_DURATION, following[0] - start) if following and following[0] > start \
            else DEFAULT_DURATION
    return start, start + duration, payload.decode("utf-8", "replace")


# -- MP4 (ISO base media) --------------------------------------------------------------------------
def _boxes(data, start=0, end=None):
    end = len(data) if end is None else end
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        header = 8
        if size == 1:
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header:
            return
        yield kind, data[pos + header:pos + size]
        pos += size


def _box(data, *path):
    for kind in path:
        found = None
        for box_kind, body in _boxes(data):
            if box_kind == kind:
                found = body
                break
        if found is None:
            return None
        data = found
    return data


def _mp4_probe(cache):
    # Top-level boxes, header by header (mdat is skipped, never read).
    pos, moov = 0, None
    for _ in range(64):
        head = cache.read(pos, 16)
        if len(head) < 8:
            break
        size, kind = struct.unpack(">I4s", head[:8])
        header = 8
        if size == 1:
            size = struct.unpack(">Q", head[8:16])[0]
            header = 16
        elif size == 0:
            size = cache.size - pos
        if size < header:
            break
        if kind == b"moov":
            if size > MAX_INDEX:
                return []
            moov = cache.read(pos + header, size - header)
            break
        pos += size
    if moov is None:
        return []
    tracks = []
    for kind, trak in _boxes(moov):
        if kind != b"trak":
            continue
        track = _mp4_track(trak)
        if track is not None:
            tracks.append(track)
    return tracks


def _mp4_track(trak):
    hdlr = _box(trak, b"mdia", b"hdlr")
    if hdlr is None or hdlr[8:12] not in (b"sbtl", b"text", b"subt"):
        return None
    stbl = _box(trak, b"mdia", b"minf", b"stbl")
    stsd = _box(stbl or b"", b"stsd")
    if not stbl or not stsd or len(stsd) < 16:
        return None
    codec = MP4_TEXT_FORMATS.get(stsd[12:16])
    if codec is None:
        return None
    tkhd = _box(trak, b"tkhd") or b""
    number = struct.unpack(">I", tkhd[20:24] if tkhd[:1] == b"\x01" else tkhd[12:16])[0] if len(tkhd) >= 24 else 0
    mdhd = _box(trak, b"mdia", b"mdhd") or b""
    if mdhd[:1] == b"\x01":
        timescale = struct.unpack(">I", mdhd[20:24])[0]
        packed = struct.unpack(">H", mdhd[32:34])[0]
    else:
        timescale = struct.unpack(">I", mdhd[12:16])[0] if len(mdhd) >= 16 else 1000
        packed = struct.unpack(">H", mdhd[20:22])[0] if len(mdhd) >= 22 else 0
    code = "".join(chr(((packed >> shift) & 0x1F) + 0x60) for shift in (10, 5, 0)) if packed else "und"
    name = _text(hdlr[24:]).strip() if len(hdlr) > 24 else ""
    if name.lower().endswith("handler") or name.lower() in ("subtitles", "text", "core media text"):
        name = ""  # the muxer's handler name, not a title
    track = Track("mp4", number, codec, _language(code), name)
    try:
        track.entries = _mp4_samples(stbl, timescale or 1000)
    except (struct.error, IndexError):
        return None
    return track if track.entries else None


def _table(body, entry, count_at=4):
    count = struct.unpack(">I", body[count_at:count_at + 4])[0]
    size = struct.calcsize(entry)
    start = count_at + 4
    return [struct.unpack(entry, body[start + i * size:start + (i + 1) * size]) for i in range(count)]


def _mp4_samples(stbl, timescale):
    """``[(offset, size, start_ms, end_ms)]`` of every sample of the track."""
    stts = _table(_box(stbl, b"stts"), ">II")
    stsc = _table(_box(stbl, b"stsc"), ">III")
    stsz_body = _box(stbl, b"stsz")
    fixed, count = struct.unpack(">II", stsz_body[4:12])
    sizes = [fixed] * count if fixed else [s[0] for s in _table(stsz_body, ">I", count_at=8)]
    stco = _box(stbl, b"stco")
    chunks = [c[0] for c in _table(stco, ">I")] if stco is not None else [c[0] for c in _table(_box(stbl, b"co64"), ">Q")]
    durations = []
    for n, delta in stts:
        durations += [delta] * n
    samples, index = [], 0
    for c, chunk_offset in enumerate(chunks, 1):
        per_chunk = 0
        for first, per, _ in stsc:
            if first <= c:
                per_chunk = per
        offset = chunk_offset
        for _ in range(per_chunk):
            if index >= len(sizes):
                break
            samples.append((offset, sizes[index]))
            offset += sizes[index]
            index += 1
    entries, clock = [], 0
    for i, (offset, size) in enumerate(samples):
        delta = durations[i] if i < len(durations) else 0
        start, end = clock * 1000 // timescale, (clock + delta) * 1000 // timescale
        clock += delta
        if size > 2:  # an empty sample (2 bytes: length 0) is a gap
            entries.append((offset, size, start, end))
    return entries


def _mp4_extract(fetcher, track, entries):
    entries = sorted(entries)
    groups, i = [], 0
    while i < len(entries):
        # Neighbouring samples are read together.
        j = i
        while j + 1 < len(entries) and entries[j + 1][0] - (entries[j][0] + entries[j][1]) < 4096 and \
                entries[j + 1][0] + entries[j + 1][1] - entries[i][0] < 256 * 1024:
            j += 1
        groups.append(entries[i:j + 1])
        i = j + 1
    pieces = [(g[0][0], g[-1][0] + g[-1][1] - g[0][0]) for g in groups]
    group_of = dict(zip(pieces, groups))
    lines = []
    for data in fetcher.batches(pieces):  # 0.40.5~beta2: a few pieces at a time
        for piece, chunk in data.items():
            base = piece[0]
            for offset, size, start, end in group_of[piece]:
                sample = chunk[offset - base:offset - base + size]
                text = _tx3g_text(sample) if track.codec == "tx3g" else _wvtt_text(sample)
                if text:
                    lines.append((start, end, text))
        del data
    return _to_cues(track, sorted(lines))


def _tx3g_text(sample):
    if len(sample) < 2:
        return ""
    length = struct.unpack(">H", sample[:2])[0]
    return sample[2:2 + length].decode("utf-8", "replace")


def _wvtt_text(sample):
    texts = []
    for kind, body in _boxes(sample):
        if kind == b"vttc":
            payload = _box(body, b"payl")
            if payload:
                texts.append(payload.decode("utf-8", "replace"))
    return "\n".join(texts)


# -- common ----------------------------------------------------------------------------------------
def _language(code):
    if not code or code.lower() in ("und", "mis", "zxx", "mul"):
        return None
    return languages.normalize(code)


def _ass_time(ms):
    cs = int(ms) // 10
    return "%d:%02d:%02d.%02d" % (cs // 360000, cs // 6000 % 60, cs // 100 % 60, cs % 100)


def _to_cues(track, lines):
    """subtitle.Cue list from ``(start_ms, end_ms, payload)``, in time order."""
    lines.sort(key=lambda item: item[0])
    if track.codec == "ass":
        # Block payload: ReadOrder, Layer, Style, Name, MarginL, MarginR, MarginV, Effect, Text.
        header = track.private.decode("utf-8", "replace") if track.private else "[Script Info]\nScriptType: v4.00+\n"
        if "[Events]" not in header:
            header += "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        events = []
        for start, end, payload in lines:
            fields = payload.split(",", 8)
            if len(fields) < 9:
                continue
            events.append("Dialogue: %s,%s,%s,%s" % (fields[1], _ass_time(start), _ass_time(end), ",".join(fields[2:])))
        return formats.parse_ass(header.rstrip("\n") + "\n" + "\n".join(events) + "\n")
    cues = []
    for i, (start, end, text) in enumerate(lines, 1):
        text = text.replace("\r\n", "\n").strip()
        if track.codec == "vtt":
            text = formats.to_srt("WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n%s\n" % text)
            parsed = subtitle.parse_srt(text)
            text = parsed[0].text if parsed else ""
        cues.append(subtitle.Cue(i, int(start), int(max(end, start + 1)), text))
    return cues
