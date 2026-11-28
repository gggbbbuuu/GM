# -*- coding: utf-8 -*-
"""Command line interface, to use and test the core outside Kodi.

    python -m subtranslate Movie.en.srt --to fr
    python -m subtranslate Movie.en.srt --to it --engine deepl --fallback google
    python -m subtranslate Movie.en.srt --to fr --engine gemini --api-key KEY
    python -m subtranslate Movie.en.srt --to fr --engine openai --preset groq --api-key KEY
    python -m subtranslate Movie.en.srt --to fr --engine openai --preset ollama --model qwen2.5:7b
"""
import argparse
import io
import logging
import os
import sys

from . import __version__, encoding, engines, filenames, languages, pipeline
from .cache import Cache


def build_parser():
    parser = argparse.ArgumentParser(prog="subtranslate", description="Translate an SRT subtitle file.")
    parser.add_argument("input", help="source subtitle (.srt, .ass, .ssa or .vtt)")
    parser.add_argument("--to", dest="target", required=True, help="target language (fr, it, pt-BR...)")
    parser.add_argument("--from", dest="source", help="source language (default: automatic)")
    parser.add_argument("--engine", default="google", choices=sorted(engines.ENGINES))
    parser.add_argument("--fallback", action="append", default=[], choices=sorted(engines.ENGINES),
                        help="fallback engine (repeatable)")
    parser.add_argument("--deepl-key", default=os.environ.get("DEEPL_API_KEY"), help="DeepL API key (or DEEPL_API_KEY)")
    parser.add_argument("--api-key", default=os.environ.get("SUBTRANSLATE_API_KEY"),
                        help="key of the gemini, openai or azure engine (or SUBTRANSLATE_API_KEY)")
    parser.add_argument("--preset", default="groq", choices=sorted(engines.PRESETS),
                        help="service of the openai engine")
    parser.add_argument("--base-url", help="server URL of the openai engine (overrides the preset)")
    parser.add_argument("--model", help="model of the AI engine")
    parser.add_argument("--region", help="region of the Azure Translator resource (azure engine)")
    parser.add_argument("--batch-size", type=int, default=80, help="lines per request for AI engines")
    parser.add_argument("--title", help="title of the video, sent to AI engines as context")
    parser.add_argument("--formality", default="default", choices=["default", "more", "less"])
    parser.add_argument("--max-line", type=int, default=42, help="max characters per line")
    parser.add_argument("--no-rewrap", action="store_true", help="do not re-wrap translated lines")
    parser.add_argument("--cache-dir", help="enable the cache in this directory")
    parser.add_argument("-o", "--output", help="output file (default: <name>.<lang>.srt)")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(message)s")
    target = languages.normalize(args.target) or args.target
    ai = {"api_key": args.api_key or "", "model": args.model or "", "batch_size": args.batch_size}
    configs = {
        "deepl": {"api_key": args.deepl_key or ""},
        "gemini": ai,
        "openai": dict(ai, preset=args.preset, base_url=args.base_url or ""),
        "azure": {"api_key": args.api_key or "", "region": args.region or ""},
    }
    chain = []
    for engine_id in [args.engine] + args.fallback:
        if engine_id not in [e.id for e in chain]:
            chain.append(engines.create(engine_id, configs.get(engine_id)))

    with io.open(args.input, "rb") as handle:
        text, enc = encoding.decode(handle.read())
    translator = pipeline.Translator(chain, cache=Cache(args.cache_dir) if args.cache_dir else None)
    options = pipeline.Options(target, args.source, args.max_line, not args.no_rewrap,
                               formality=args.formality, media={"title": args.title})

    def progress(done, total, engine_name):
        sys.stderr.write("\r%s: %d/%d" % (engine_name, done, total))
        sys.stderr.flush()

    try:
        result = translator.translate_srt(text, options, progress)
    except pipeline.TranslationError as err:
        sys.stderr.write("\nError (%s): %s\n" % (err.code, err))
        return 1
    output = args.output or os.path.join(os.path.dirname(os.path.abspath(args.input)),
                                         filenames.output_name(args.input, target))
    with io.open(output, "w", encoding="utf-8") as handle:
        handle.write(result.text)
    sys.stderr.write("\n%d cues (%s -> %s, %s, source encoding %s)%s\n-> %s\n" % (
        result.cues, result.detected_source or "?", target, ", ".join(result.engines_used) or "cache",
        enc, " [cache]" if result.from_cache else "", output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
