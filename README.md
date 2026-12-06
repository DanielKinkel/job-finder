# Job finder

Every morning a GitHub Action collects new job postings, merges duplicates, has Claude score the new
ones against `profile.md` (0–100, two tracks: public health and transitional roles), updates the
dashboard on Cloudflare Pages and emails new matches scoring 70 or higher.

- `profile.md` – the CV and preferences used for scoring. Edit it to change what counts as a good match.
- `jobfinder/sources.py` – the job sources and search terms.
- `data/jobs.json` – everything seen so far (updated by the daily run).
- Run it by hand: **Actions → Daily job finder → Run workflow**.

## Settings (Settings → Secrets and variables → Actions)

Secrets: `ANTHROPIC_API_KEY`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_TO`
(comma-separated), `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`.
Variables (optional): `DASHBOARD_URL`, `MIN_SCORE` (default 70).
