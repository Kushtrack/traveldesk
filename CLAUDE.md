# traveldesk: project memory

Axestrack's Travel Desk (PRD v1.1) on WhatsApp, number "Travel Desk" +91 22 6998 7504 (Axestrack's WhatsApp Business account and Meta app).
Repo GitHub `Kushtrack/traveldesk` (push to `main`; nothing auto-deploys). Owner Kushal Gajjar.

## What runs (aterp `~/traveldesk`, since 1 Dec 2026 entirely on Axestrack's side)
- **Service** `traveldesk/` (127.0.0.1:17900): rules, records, approvals, desk, Prime's people list, the ERP's door `/erp/v1`
  (`erp.py`; spec for the ERP team: traveller notice, urgent approval, desk share). Data: schema `travel` in database `axeserp`, login `travel_desk`.
- **WhatsApp process** `traveldesk/wa/` (127.0.0.1:17901): Meta's webhook (signature checked), the chat (`flow.py`: Claude Haiku, Gemini
  fallback; voice notes/photos via Gemini), `/td/deliver` (the service's only way to send; loopback), files in `~/traveldesk/media`.
- Public (nginx, meeting.xswift.biz): `/travel-desk/erp/` -> service `/erp/`; `/travel-desk/wa/webhook`, `/travel-desk/wa/files/` -> WhatsApp process.
  Old: `copilot.xswift.biz/traveldesk/` (whole service, token) still exists; not used once the old chat host is retired.
- Meta: per-number webhook override `deploy/meta_switch.py --show | --to-aterp | --to-old` (way back values in `run/old.env`).

## Rules
- LIVE since 7 Dec 2026 (Kushal: "Release"): `TD_ALLOW` removed (old value in aterp `run/td_allow.bak`), `TD_MODE=notify` set so the number only sends what the ERP asks for. Way back: put `TD_ALLOW=<numbers>` back in `.env` and restart both processes.
- Chat style fixed by Kushal: minimal text, one question per message, one trip at a time, travellers see one code (V-).
- PRD's WhatsApp extract: notification channel only (`TD_MODE=notify`); the full chat stays in test mode until Kushal switches.
- No effect on any production: every switch has a way back; bounded processes (nice 5, ulimit, watchdog, one DB connection).
- Secrets only in `~/traveldesk/.env` and `run/` (mode 600), never in git.
- Deploy: `git archive HEAD traveldesk deploy tests | ssh srv 'tar -x -C ~/traveldesk'`, `sed -i 's/\r$//'` on .sh, `py_compile`, then
  `deploy/stop.sh; deploy/start.sh` (service) and/or `deploy/wa_stop.sh; deploy/wa_start.sh` (WhatsApp). Never extract from `~`.

## The ERP's door: how it works now (2 Dec 2026)
- Spec for the ERP team: `travel-desk-erp-api.md` (in the notes outside this repo) (top block = current). ERP team's answers in the Kriti chat (30 Nov): the tap IS the approval, we POST it to their webhook, they send the resolved approver and code/name/mobile, files are signed https links.
- Templates for the door are `td_notice_fyi`, `td_desk_share`, `td_desk_file` (`deploy/templates.py --show|--submit`): the old three say "reply here", which the PRD forbids. Kushal approves the wording before anything goes to Meta; until Meta approves, sends outside the 24 h window fail safe.
- Write-back not yet on: set `TD_ERP_CALLBACK_URL` + `TD_ERP_CALLBACK_KEY` (+ `TD_ERP_CALLBACK_HEADER`) only after the ERP team's sample confirms header and body (values in `traveldesk-erp-callback.txt` in the secrets folder).
- Shared Postgres has hit its connection limit: the service keeps ONE connection (`TD_DB_IDLE_S=0`) and warms it at start; `GET /health/db` on loopback tells if it is reachable. Never go back to releasing it when idle.
- Scripts extracted from a Windows archive lose the exec bit: run `bash deploy/stop.sh` etc.

## Tests
`python tests/test_traveldesk.py`, `test_traveldesk_erp.py`, `test_wa_app.py`, `test_wa_flow.py`, `test_names.py` (no old names);
`tests/eval_real.py` calls the real models (a few cents, needs keys in `.env`).
Real Postgres run: `TD_TEST_PG=<dsn> TD_SCHEMA=travel_test` (drops that schema; refuses `travel`).
