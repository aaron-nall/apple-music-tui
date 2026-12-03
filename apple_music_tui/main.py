import argparse
import asyncio
import logging
import sys

from apple_music_tui.app import AppleMusicApp
from apple_music_tui.config import load_config
from apple_music_tui.library_cache import LibraryCache
from apple_music_tui.providers.registry import build_default_registry

_log = logging.getLogger(__name__)


async def _run_update_cache() -> None:
    cache = LibraryCache()
    registry = build_default_registry(load_config(), cache)
    try:
        for provider in registry.providers:
            print(f"Updating {provider.name}...")
            await provider.start()
            await provider.sync(force=True, progress=lambda msg: print(f"  {msg}"))
        print("Cache update complete.")
    except Exception:
        _log.exception("Cache update failed")
        print("Error: cache update failed. Check logs for details.", file=sys.stderr)
        sys.exit(1)
    finally:
        await registry.aclose()
        cache.close()


def main() -> None:
    parser = argparse.ArgumentParser(prog="apple-music-tui")
    parser.add_argument(
        "--update-cache",
        action="store_true",
        help="Refresh the library cache without launching the TUI.",
    )
    args = parser.parse_args()

    if args.update_cache:
        logging.basicConfig(level=logging.WARNING)
        asyncio.run(_run_update_cache())
    else:
        app = AppleMusicApp()
        app.run()


if __name__ == "__main__":
    main()
