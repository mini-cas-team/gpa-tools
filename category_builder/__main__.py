"""python -m category_builder --category STEM [--builder jev] [--publish]

Runs one category builder (default: config.yaml's active-category-builder)
into <work-folder>/<builder>/; --publish then copies <cat>_gpa.csv to
out-folder (same as python -m out_builder).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from . import active, get, names
from .common import RunError
from .naming import category_arg

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _disconnect(raw: dict) -> None:
    """Free the cloud account for another computer of it (one works at a time)."""
    from .definitions import cloud_for

    cloud = cloud_for(raw)
    if cloud is not None and hasattr(cloud, "disconnect"):
        try:
            cloud.disconnect()
        except Exception:  # noqa: BLE001  offline: the server frees it 30 minutes after the last request
            pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m category_builder", description=__doc__)
    ap.add_argument("--category", required=True, type=category_arg, help="category name, e.g. STEM or \"Business Administration\"")
    ap.add_argument("--builder", choices=names(), help="default: active-category-builder")
    ap.add_argument("--config", type=Path, default=PROJECT_ROOT / "config.yaml")
    ap.add_argument("--limit", type=int, help="only process the first N students (for testing)")
    ap.add_argument("--publish", action="store_true", help="copy the result to out-folder")
    args = ap.parse_args(argv)

    raw = yaml.safe_load(args.config.read_text(encoding="utf-8")) or {}
    name = args.builder or active(raw)
    builder = get(name)
    cfg = builder.load_config(args.config)
    if hasattr(builder, "setup_logging"):
        builder.setup_logging(cfg["log"])
    try:
        builder.run(cfg, args.category, limit=args.limit)
    except RunError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        _disconnect(raw)
    if args.publish:
        from out_builder import publish

        try:
            print(f"published {publish(raw, name, args.category)}")
        except (OSError, KeyError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
