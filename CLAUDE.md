# Working on this repository

- Increase `BUILD` in `app/build.py` by one in every change pushed to `main`. The app shows it in its footer and at `/healthz`.
- Run `python -m pytest -q` before pushing.
- Never commit positions, passwords or API keys. Positions live in the database; keys live in Railway variables.
- Railway deploys `main` automatically. The service must stay at one replica (the price refresh runs in-process).
- Two Railway services run this repo on purpose, one portfolio each: `web` (web-production-8f798, database `Postgres`) and `equity-position-book` (equity-position-book-production, database `Postgres-RSOu`). They are meant to show different positions. Never point one at the other's database, redirect one to the other, merge them or add a mirror/proxy mode; a push to `main` deploys both.
