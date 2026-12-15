# Shelly Energy Monitor

Energy logger and live dashboards for one or more **Shelly Plug PM Gen3**
(LearningFactory5.0). It polls all plugs over Wi-Fi in the same cycle, stores
every reading in SQLite, shows a dashboard per plug plus a combined one, and
exports to Excel. Pure Python 3.8+, no packages to install.

**New here? Follow the step-by-step guide: [`docs/Setup_Guide.docx`](docs/Setup_Guide.docx)**
(plugs → Windows laptop → GitHub branch → Linux PC with monitor).

```
Wall -> Shelly plug 1 -> extension board        Wall -> Shelly plug 2 -> robot cell
              \________________ Wi-Fi (local network) ________________/
                                     v
              Linux desktop: shelly_dashboard.py (systemd service)
                 |-> data/shelly_energy.db   (all readings, both plugs)
                 '-> http://<desktop-ip>:8080/            combined dashboard
                     http://<desktop-ip>:8080/plug/p1     plug 1
                     http://<desktop-ip>:8080/plug/p2     plug 2
```

## Dashboards

| URL | Shows |
|---|---|
| `/` | **Combined**: all plugs added up, plus the split per plug (live power per plug, share of today's energy, one line per plug in the power chart, stacked energy bars) |
| `/plug/p1`, `/plug/p2`, ... | one plug on its own, with the min/max band on longer power ranges |

With only one plug configured there are no tabs: `/` shows that plug directly,
and the tabs and combined view appear as soon as `SHELLY_PLUG_2` is set.
Tabs at the top switch between them; the dot on each tab shows whether that plug
is online. Every dashboard has its own "since logging started" card and Excel
export. Combined values are exact sums: both plugs are polled at the same moment
and stored under the same timestamp.

## Repository layout

| Path | Purpose |
|---|---|
| `shelly_dashboard.py` | logger, web dashboard and Excel export (one file) |
| `shelly.env.example` | settings template. Copy to `shelly.env` on each machine |
| `start_windows.bat` | start on Windows with the settings from `shelly.env` |
| `deploy/install.sh` | install as a systemd service on Linux |
| `deploy/update.sh` | `git pull` + restart the service |
| `deploy/uninstall.sh` | remove the service (keeps data) |
| `deploy/install_shortcuts.sh` | creates the `shelly_dashboard` command, app icon, Downloads starter and Desktop icon (run by install.sh) |
| `deploy/show_on_monitor.sh` | open the dashboard full screen on the PC's monitor, optional autostart |
| `docs/Setup_Guide.docx` | complete step-by-step setup guide |
| `data/` | database files. Not in Git |

`shelly.env` (your IP, price, password) and everything in `data/` are in
`.gitignore`. Code goes through GitHub, settings and measurements stay on each
machine.

## Settings

All settings live in `shelly.env` next to the script. Command-line options
override them (`python3 shelly_dashboard.py --help`).

| Variable | Default | Meaning |
|---|---|---|
| `SHELLY_PLUG_1`, `SHELLY_PLUG_2`, ... | | `Display name,IP address` for each plug |
| `SHELLY_PASSWORD` | | only if auth is enabled, applies to all plugs |
| `SHELLY_PLUG_<n>_PASSWORD` | | password for one plug |
| `SHELLY_PRICE` | 0.30 | €/kWh |
| `SHELLY_CO2` | 0.38 | kg CO₂/kWh (placeholder, set a real value) |
| `SHELLY_INTERVAL` | 2 | seconds between readings |
| `SHELLY_PORT` | 8080 | dashboard port |
| `SHELLY_HOST` | 0.0.0.0 | bind address |
| `SHELLY_DB` | data/shelly_energy.db | database file (relative to the repo) |
| `SHELLY_DEMO` | 0 | 1 = two simulated plugs (uses `data/shelly_demo.db`) |

The number in `SHELLY_PLUG_<n>` is the plug's permanent id in the database
(`p1`, `p2`, ...). Renaming a plug is fine at any time. Don't renumber plugs, or
the history of one ends up under the other. To add a third plug, add
`SHELLY_PLUG_3=...` and restart. On the command line use
`--plug "Name,IP"` once per plug.

Older settings with a single `SHELLY_IP=` still work (that plug becomes `p1`).
Databases from the single-plug version are upgraded automatically on the first
start and their readings are assigned to `p1`.

---

This folder (`energy-monitor/`) lives in the branch `feat/drawer-picking` of the
project repository. Replace `<owner>/<repo>` below with that repository.

## A. Develop and test on the Windows laptop

```powershell
cd $HOME\Documents
git clone https://github.com/<owner>/<repo>.git
cd <repo>
git switch feat/drawer-picking
cd energy-monitor
copy shelly.env.example shelly.env
notepad shelly.env            # set SHELLY_PLUG_1, SHELLY_PLUG_2, price
py shelly_dashboard.py --demo # test with two simulated plugs
py shelly_dashboard.py        # real plugs
```

Open http://localhost:8080. Or double-click `start_windows.bat`.

Commit and push changes (from the repository folder):

```powershell
git add energy-monitor
git commit -m "Describe the change"
git push
```

## B. Install on the Linux PC with the monitor

The PC must be on the same Wi-Fi/network as the plugs.

```bash
sudo apt install git python3 gh chromium-browser
gh auth login                                   # only for a private repository
git clone -b feat/drawer-picking https://github.com/<owner>/<repo>.git ~/<repo>
cd ~/<repo>/energy-monitor
bash deploy/install.sh                # first run creates shelly.env and stops
nano shelly.env                       # set SHELLY_PLUG_1, SHELLY_PLUG_2, price
bash deploy/install.sh                # installs and starts the service
```

If the repository is already on that PC: `cd ~/<repo>`, `git fetch`,
`git switch feat/drawer-picking`, `git pull`, then continue with `cd energy-monitor`.

The script checks Python, tests whether each plug answers, installs the
`shelly-energy` systemd service (starts at boot, restarts after crashes) and
opens the port in `ufw` if that firewall is active.

Show it on the monitor, full screen:

```bash
bash deploy/show_on_monitor.sh                          # combined dashboard now
bash deploy/show_on_monitor.sh --autostart "/?rotate=30"  # after every login, cycling all dashboards
```

Open it any time without blocking a terminal (created by `install.sh`, or
`bash deploy/install_shortcuts.sh` on its own):

- type `shelly_dashboard` in a terminal (or Alt+F2), optionally with a page: `shelly_dashboard /plug/p1`
- app menu: press Super, type `shelly_dashboard`, right-click > Pin to Dash
- `~/Downloads/shelly_dashboard.sh`: right-click > Run as a Program
- Desktop icon `shelly_dashboard` (first time: right-click > Allow Launching)

`bash deploy/install_shortcuts.sh --remove` removes them again.

Any dashboard URL accepts `?rotate=30` to cycle Combined → plug 1 → plug 2
every 30 s. Leave full screen with Alt+F4. `--remove-autostart` undoes autostart.

Other devices: `http://<pc-ip>:8080`.

## C. Update the PC after a push

```bash
cd ~/<repo>/energy-monitor
bash deploy/update.sh
```

Data and settings are not touched. The gap during the restart is a few seconds,
and no energy is lost because totals come from the plugs' own counters.

## Everyday commands (Linux)

```bash
systemctl status shelly-energy          # running?
journalctl -u shelly-energy -f          # live log (plug reachable / not reachable)
sudo systemctl restart shelly-energy    # after editing shelly.env
python3 shelly_dashboard.py --export dec.xlsx --from 2026-12-01 --to 2026-12-31            # combined
python3 shelly_dashboard.py --export dec_p1.xlsx --scope p1 --from 2026-12-01 --to 2026-12-31 # one plug
```

The export command works while the service is running.

Only one machine should poll the plugs at a time (the Linux PC), otherwise
you get two separate histories.

## Dashboard contents

- Power meter (gauge) with base-load and today's-average markers, scaled to the
  typical maximum of the last 7 days, plus a load level (standby / active / high)
- Small meters for voltage (allowed range 207–253 V) and power factor
- Today vs. usual: energy so far today against the average day (last 7 full days) and yesterday
- Where today's energy went: standby (base load) vs. active use, with projections per day, month and year
- Heatmap: energy per hour for the last 14 days, to see working hours, weekends and night load
- Power distribution: hours spent at each power level in the last 24 h
- Voltage quality: 5-minute average, min and max over the last 24 h

- Live: power, apparent power, voltage, current, power factor, frequency
  (combined: total power and current, average voltage, overall power factor)
- Today: kWh, cost, CO₂, peak, base load (5th percentile over 24 h), yesterday, last 7 days
- Since logging started: total kWh, cost, CO₂, running time, data coverage,
  average power, highest peak, readings stored, plug's own lifetime counter
- Charts: power 15 min to 7 days, Wh per hour today, kWh per day for 14 days
- Export to Excel: choose period and resolution, download .xlsx

## Excel export

Sheets: **Summary**, **Daily**, **Hourly**, **Readings** (every reading, or
1 min / 15 min / 1 h averages). Each dashboard exports its own scope: a single
plug gets all its measured values, the combined export gets totals plus one
column per plug, and the Summary sheet shows each plug's kWh and share. Times are Excel date cells in local time,
headers are frozen and filterable. Excel holds about 1 million rows, roughly
24 days of 2-second readings. Larger raw exports switch the Readings sheet to
1-minute averages automatically. Via URL:
`/api/export.xlsx?scope=all&from=2026-12-01&to=2026-12-07&res=raw` (`scope=p1` for one plug).

## Data and backup

Every reading is kept, including the plug's full JSON reply: about 15 MB per
plug per day at 2 s, 5 to 6 GB per plug per year (`SHELLY_INTERVAL=10` for a fifth). Energy totals come from
the plug's `aenergy.total` counter, so they stay correct across downtime.

Back up while running:

```bash
sqlite3 data/shelly_energy.db ".backup /path/to/backup/shelly_$(date +%F).db"
```

## Plug setup (once)

1. Plug in, LED flashes blue. Connect to Wi-Fi `ShellyPlugPMG3-XXXX`.
2. Open http://192.168.33.1, **Settings → Wi-Fi**, enter the 2.4 GHz network.
3. Find the IP in the router and reserve it (fixed IP).
4. Check: `http://<plug-ip>/rpc/PM1.GetStatus?id=0` shows `apower`, `voltage`.
5. Repeat for the second plug. The plugs can be set up one after the other.

## Troubleshooting

| Problem | Fix |
|---|---|
| Log says "<plug>: not reachable" | wrong IP, different network/VLAN, or plug offline. Check with the URL above. The other plugs keep logging |
| Combined dashboard shows "1 of 2 plugs online" | one plug is offline; the combined values then only contain the online plug |
| HTTP 401 | set `SHELLY_PASSWORD` in `shelly.env` |
| Dashboard not reachable from laptop | firewall on the desktop: `sudo ufw allow 8080/tcp` |
| `Address already in use` | another instance runs, or change `SHELLY_PORT` |
| `bash\r: No such file` on Linux | scripts got Windows line endings. `.gitattributes` prevents this. Fix once with `sed -i 's/\r$//' deploy/*.sh` |
| Service won't start | `journalctl -u shelly-energy -n 50` shows the error |
