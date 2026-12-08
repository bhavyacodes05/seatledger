# Run SeatLedger

The app needs Python 3.10+ and uses only the standard library.

**Windows (PowerShell)**

```powershell
py -3 app.py --hold-seconds 15
```

**macOS/Linux**

```sh
python3 app.py --hold-seconds 15
```

Open [127.0.0.1:8101](http://127.0.0.1:8101). The server only binds to loopback. Stop it with Ctrl+C. Use a new filename with `--db fresh.sqlite3` to start with a clean venue, and use `--port 8102` if the default port is already in use. If you pass a DB created with the original version, SeatLedger adds audit and cancellation tables without discarding the current inventory.

## Tests

**HTTP checks** (uses temporary databases):

```powershell
py -3 -m unittest -v
```

**Optional Chromium browser regression** (does not modify the app's dependencies):

```powershell
py -3 -m pip install playwright
py -3 -m playwright install chromium
py -3 browser_smoke.py
```

On macOS/Linux, replace `py -3` with `python3`. To use an existing Chromium executable, set the `CHROMIUM_PATH` environment variable before running the browser regression. The browser test launches the CLI with an isolated temporary database on an available port.
