# -*- coding: utf-8 -*-
"""Disk cache of translated subtitles.

- Never translate the same file twice with the same settings.
- Remember the hash of every produced file so that a translated subtitle
  (even once copied and renamed by Kodi) is not offered as a source again.
"""
import hashlib
import io
import json
import os


def _normalize(text):
    return text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n").strip()


def text_hash(text):
    return hashlib.sha1(_normalize(text).encode("utf-8")).hexdigest()


class Cache(object):
    INDEX = "outputs.json"

    def __init__(self, directory, max_entries=500):
        self.directory = directory
        self.max_entries = max_entries
        self._outputs = None

    def _ensure_dir(self):
        if not os.path.isdir(self.directory):
            os.makedirs(self.directory)

    def key(self, source_text, target, engine_ids, signature=""):
        raw = "|".join([text_hash(source_text), target, ",".join(engine_ids), signature])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _path(self, key):
        return os.path.join(self.directory, key + ".srt")

    def get(self, key):
        path = self._path(key)
        if not os.path.isfile(path):
            return None
        with io.open(path, "r", encoding="utf-8") as handle:
            return handle.read()

    def put(self, key, text):
        self._ensure_dir()
        with io.open(self._path(key), "w", encoding="utf-8") as handle:
            handle.write(text)
        self.register_output(text)
        self.drop_partial(key)
        self._prune()

    # -- translations not finished (0.39.2~beta17, user request: continued, not started again) --------------
    def _partial_path(self, key):
        return os.path.join(self.directory, key + ".partial.json")

    def get_partial(self, key):
        """``{source line: translation}`` of a translation not finished, or {}."""
        try:
            with io.open(self._partial_path(key), "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (IOError, OSError, ValueError):
            return {}

    def put_partial(self, key, translations):
        try:
            self._ensure_dir()
            path = self._partial_path(key)
            with io.open(path + ".tmp", "w", encoding="utf-8") as handle:
                handle.write(json.dumps(translations, ensure_ascii=False))
            os.replace(path + ".tmp", path)
        except (IOError, OSError):
            pass

    def drop_partial(self, key):
        try:
            os.remove(self._partial_path(key))
        except OSError:
            pass

    # -- produced files ----------------------------------------------------
    def _load_outputs(self):
        if self._outputs is None:
            path = os.path.join(self.directory, self.INDEX)
            try:
                with io.open(path, "r", encoding="utf-8") as handle:
                    self._outputs = list(json.load(handle))
            except (IOError, OSError, ValueError):
                self._outputs = []
        return self._outputs

    def register_output(self, text):
        outputs = self._load_outputs()
        digest = text_hash(text)
        if digest in outputs:
            return
        outputs.append(digest)
        del outputs[:-5000]
        self._ensure_dir()
        with io.open(os.path.join(self.directory, self.INDEX), "w", encoding="utf-8") as handle:
            handle.write(json.dumps(outputs))

    def is_own_output(self, text):
        return text_hash(text) in self._load_outputs()

    # -- maintenance -------------------------------------------------------
    def entries(self):
        if not os.path.isdir(self.directory):
            return []
        files = [os.path.join(self.directory, f) for f in os.listdir(self.directory) if f.endswith(".srt")]
        return sorted(files, key=os.path.getmtime)

    def _prune(self):
        files = self.entries()
        for path in files[: max(0, len(files) - self.max_entries)]:
            try:
                os.remove(path)
            except OSError:
                pass

    def size(self):
        return sum(os.path.getsize(path) for path in self.entries())

    def clear(self):
        for path in self.entries():
            try:
                os.remove(path)
            except OSError:
                pass
