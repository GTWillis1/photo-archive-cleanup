#!/usr/bin/env python3
"""Photo Dedupe: find duplicate / near-duplicate photos and videos and review them.

    python dedupe.py "D:\\Family Photos"
    python dedupe.py "D:\\Family Photos" --report dupes.csv   (no GUI)
"""
import argparse
import multiprocessing
import sys


def main() -> int:
    ap = argparse.ArgumentParser(description="Find and review duplicate photos and videos.")
    ap.add_argument("folder", nargs="?", help="Photo library folder (prompted if omitted)")
    ap.add_argument("--db", help="Index database file (default: in your user app-data folder)")
    ap.add_argument("--holding-dir", help="Where removed files are moved (default: <folder>/_removed_duplicates)")
    ap.add_argument("--workers", type=int, help="Worker processes for indexing (default: CPU count)")
    ap.add_argument("--rescan", action="store_true", help="Re-analyse every file, ignoring the cache")
    ap.add_argument("--report", metavar="CSV", help="Don't open the GUI; write all duplicate pairs to a CSV")
    ap.add_argument("--min-confidence", type=int, metavar="PCT",
                    help="Only show matches at or above this confidence, 0-100 (default 50; adjustable in the app)")
    ap.add_argument("--max-distance", type=int, metavar="N",
                    help="Candidate search depth: max perceptual-hash distance 4-24 (default 16). "
                         "Higher finds more heavily edited copies but takes longer")
    ap.add_argument("--media", choices=["photos", "videos", "both"],
                    help="What to compare (default: both for --report; last used in the app)")
    args = ap.parse_args()

    if args.report:
        if not args.folder:
            ap.error("--report needs a folder")
        from photodedupe.report import write_report
        return write_report(args.folder, args.report, args.db, args.holding_dir,
                            args.workers, args.rescan,
                            50 if args.min_confidence is None else args.min_confidence,
                            args.max_distance or 16,
                            {"photos": ("image",), "videos": ("video",)}.get(args.media, ("image", "video")))

    from photodedupe.gui import run_gui
    return run_gui(args.folder, args.db, args.holding_dir, args.workers, args.rescan,
                   args.min_confidence, args.max_distance, args.media)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
