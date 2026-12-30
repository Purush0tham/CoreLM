"""Entry point: python server/run.py"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent))

if __name__ == "__main__":
    import uvicorn
    from corelm.config import BIND, PORT

    uvicorn.run("corelm.app:app", host=BIND, port=PORT, log_level="warning")
