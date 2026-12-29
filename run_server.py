"""Convenience launcher: python run_server.py [--transport stdio|streamable-http|sse] ..."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from docmaker_mcp.server import main

if __name__ == "__main__":
    main()
