"""HyperMemory CLI — persistent memory graph for AI agents.

All data commands output JSON to stdout. Status/error messages go to stderr.
Pipe-friendly by design: `hm recall "auth" | jq '.nodes[].key'`
"""

from .client import HyperMemoryClient
from .commands import app
from .config import load_config

# HyperMemoryClient and load_config are re-exported so callers and tests can
# patch them at hypermemory_cli.main.
__all__ = ["HyperMemoryClient", "app", "load_config", "main"]


def main() -> None:
    app()


if __name__ == "__main__":
    main()
