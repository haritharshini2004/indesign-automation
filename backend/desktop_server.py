import argparse
import multiprocessing
import os
import sys
from pathlib import Path


def main() -> None:
    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser(description="Document Reconstruction Studio Desktop Backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    # Ensure relative imports and bundled resources resolve cleanly when frozen
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base_dir = Path(sys._MEIPASS)
        if str(base_dir) not in sys.path:
            sys.path.insert(0, str(base_dir))
    else:
        base_dir = Path(__file__).resolve().parent
        if str(base_dir) not in sys.path:
            sys.path.insert(0, str(base_dir))

    import uvicorn
    from app.main import app

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
