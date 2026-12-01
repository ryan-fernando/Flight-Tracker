# ✈️ Flight price tracker

Checks flight prices twice a day (7 am and 6 pm Vancouver time) and keeps a running price history.

| Route | What it checks |
|---|---|
| **Vancouver → Cancún** | Round trip: the next Thursday within 7 days, returning Sunday **and** Monday (two searches) |
| **Vancouver → Chicago** | One-way: every departure day for the next 7 days, to O'Hare (ORD) and Midway (MDW) |

Prices come from **Google Flights**, which shows the airlines' own fares (Air Canada, WestJet, United, Flair, and others) in one place. Airline sites block automated scrapers, so this is the reliable way to get their prices.

**What you get:**
- `data/prices.csv`: every check, with one row per airline per date and its cheapest fare. It opens in Excel or Google Sheets.
- **Price-drop email**: when an itinerary is at least $10 cheaper than its lowest logged price, or at/below a target price you set.
- **Summary email** after each run, with the cheapest option for each date. Each price links to that Google Flights search so you can book.
- `data/latest.md` and the GitHub Actions run page show the latest table.

---

## Setup (about 10 minutes)

### 1. Put the code on GitHub
1. Create a free account at github.com if you don't have one.
2. Click **New repository**. Name it `flight-tracker`, choose **Private**, and click **Create**.
3. On the new repo page, click **uploading an existing file**. Drag in everything from this folder, **including the `.github` folder**, then click **Commit changes**.
   - On a Mac, press `Cmd + Shift + .` in Finder to see the hidden `.github` folder. If dragging it doesn't work, use the Git commands at the bottom of this file instead.

### 2. Set up the email
These steps are for Gmail. Other providers are listed below.
1. Turn on 2-Step Verification for your Google account. Then go to <https://myaccount.google.com/apppasswords> and create an app password named "flight tracker". Copy the 16-character password.
2. In your repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add these:

| Secret name | Value |
|---|---|
| `SMTP_HOST` | `smtp.gmail.com` |
| `SMTP_PORT` | `587` |
| `SMTP_USER` | your Gmail address |
| `SMTP_PASSWORD` | the 16-character app password |
| `EMAIL_TO` | where alerts should go (can be the same address; separate several with commas) |

Outlook/Hotmail: `smtp-mail.outlook.com`, port `587`. iCloud: `smtp.mail.me.com`, port `587` (needs an app-specific password).

### 3. Turn it on and test it
1. Open the **Actions** tab. If asked, click **I understand my workflows, go ahead and enable them**.
2. Click **Track flight prices → Run workflow**. A check runs right away. After about a minute, look for the email and for `data/prices.csv` in the repo.
3. That's it. It now runs on its own every morning and evening.

> On the very first run there's no earlier price to compare against, so you'll get a summary but no drop alerts. Alerts start from the second run.

---

## Changing what it tracks
Edit `config.toml`. You can do it on GitHub: open the file, click the ✏️ pencil, then commit.

- **Pin a specific Cancún week:** uncomment `target_depart_date = "2027-02-11"` and set your Thursday.
- **Alert at a price:** uncomment `target_price = 600` under a route.
- **One summary email a day instead of two:** set `summary_runs = "evening"`.
- **Look further ahead:** change `window_days`.
- **Add a route:** copy a `[[routes]]` block and give it a new `id`.
- **Change run times:** change `morning_hour`/`evening_hour`, and update the cron lines in `.github/workflows/track.yml` to match (they're in UTC; Vancouver is UTC-7).

## Good to know
- Prices are per person, in CAD, economy. The adult count and cabin can be changed at the top of `config.toml`.
- Cancún prices are **round-trip totals**. The airline, stops and times shown are for the outbound flight.
- GitHub sometimes starts scheduled runs a few minutes late. Each run has a backup trigger an hour later, so a skipped run is covered.
- If every search fails (for example because Google changed its page), you'll get a "⚠️ every search failed" email, and GitHub also emails you about the failed run. The usual fix is to bump the `fast-flights` version in `requirements.txt`.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. That won't happen here, because each run commits the new prices.

## Running it on your own computer (optional)
```bash
pip install -r requirements.txt
python tracker.py --force --dry-run   # check now, print results, don't save or email
python tracker.py --force             # check now and save
```

## Uploading with Git instead of the browser
```bash
cd flight-tracker
git init && git add . && git commit -m "Flight tracker"
git branch -M main
git remote add origin https://github.com/<your-username>/flight-tracker.git
git push -u origin main
```
