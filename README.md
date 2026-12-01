# DrainWatch
CPC357 Project

## Running the dashboard

The frontend lives in `dashboard/`. There are two ways to open it, depending on whether you want the simulated demo or the version wired to a backend.

### 1. Demo mode (no backend)

Serves the page statically and plays a simulated storm entirely in the browser.

```
cd dashboard
python -m http.server 8000
```

Open `http://localhost:8000/templates/index.html`.

### 2. Live mode (mock backend)

Runs the page against `mock_api.py`, a fake Flask backend that speaks the same API the real backend will use. Needs Flask (`pip install flask`).

```
cd dashboard
python mock_api.py
```

Open `http://localhost:5001`. A simulated storm peaks every 20 minutes. Useful extras while it's running:

- `http://localhost:5001/mock/offline` — takes the node offline
- `http://localhost:5001/mock/online` — brings it back online and replays the gap with back-filled readings

`mock_api.py` is for development only and is never deployed.
