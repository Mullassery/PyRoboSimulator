"""Run PyRoboSimulator API server."""

try:
    import uvicorn
except ImportError as exc:
    raise SystemExit(
        "The API server needs extra packages: pip install 'pyrobosimulator[api]'"
    ) from exc

from .api import create_app

if __name__ == "__main__":
    app = create_app()
    uvicorn.run(app, host="0.0.0.0", port=8000)
