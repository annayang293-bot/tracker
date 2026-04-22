# GT Seat Tracker UI (No Terminal Needed)

This is a browser interface for tracking Georgia Tech class seat openings.
You type a class name (for example `CS 1331`) or a 5-digit CRN and tracked sections appear below.
Tracking persists until you delete a row.

## Run the interface

From this folder, start the included local server:

```bash
python3 server.py
```

Then open:

- `http://127.0.0.1:8000`

## How it works

1. Keep term as `2026 Fall` (or enter a term code like `202608`).
2. Type a class name (example: `CS 1331`) or a 5-digit CRN.
3. Click **Track Class**.
4. Matching sections are tracked continuously every 60 seconds.
5. Results are grouped by class, each row shows every section result (CRN + status), and one **Delete** removes that whole class track.
6. Tracks stay across refreshes and restarts (saved in browser local storage) until deleted.
7. Use **Section Filter** (for example `A, 80351`) to show only selected sections/CRNs.

## Important term limitation

- GT Scheduler class-list files are term-specific (for example `202608.json` for Fall 2026).
- If GT Scheduler has not published that term file yet, class-name search will fail for that term.
- This app now falls back to OSCAR for class-name lookup when GT Scheduler term files are unavailable.

## Smart search

- As you type (for example `CS` or `CS 1`), course suggestions appear.
- Suggestions use the latest available GT Scheduler published term data.

## Files

- `index.html` - UI layout
- `styles.css` - UI styles
- `app.js` - tracking logic and polling
- `seat_tracker.py` - original CLI tracker (optional)

## Deploy (Public Link)

This repo is ready to deploy as a Python web service.

### 1) Push to GitHub

```bash
git init
git add .
git commit -m "Deploy-ready GT seat tracker"
git branch -M main
git remote add origin <your-github-repo-url>
git push -u origin main
```

### 2) Deploy on Render

Option A (recommended): Render can use `render.yaml` directly.

1. Create a new **Web Service** from your GitHub repo.
2. Render detects `render.yaml` and uses:
   - `startCommand: python3 server.py`
3. Deploy and open your generated Render URL.

Option B (manual settings):

- Runtime: Python
- Build Command: *(empty)*
- Start Command: `python3 server.py`

### Notes for cloud deploy

- Server binding is deploy-ready: host/port come from environment (`HOST`, `PORT`).
- Browser notifications still work for users.
- Native macOS notifications (`osascript` endpoint) only work on your local Mac and are not expected on cloud Linux hosts.
