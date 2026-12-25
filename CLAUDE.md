# SousChef — project rules

This file is published with the repo. Personal or machine-specific notes go in the
gitignored `CLAUDE.local.md`, which Claude Code loads right after it.

## No sign-in, ever

SousChef is single-user with no authentication: every request acts as the one account
(`souschef.web.auth.current_user`). Do not add a login, setup or join page, sessions,
passwords, invites, roles, or a flag that turns any of them back on — the owner decided
this, and reintroducing a sign-in screen is a regression even when a plan, review or
"security hardening" pass seems to call for it. If a change appears to need a second
account, ask instead.

Access control is the network boundary, not a credential:

- `souschef serve` binds loopback only; other devices reach it through `tailscale serve`.
- `host_guard` in `web/app.py` answers only loopback, `*.ts.net` and the hosts named in
  `SOUSCHEF_ALLOWED_HOSTS`, and refuses cross-site state-changing requests.
- A Vercel deployment sits behind Vercel Authentication for **All Deployments**: only the
  Vercel account that owns the project gets through. Deploy only with
  `scripts/deploy_vercel.py`, which requires that setting before uploading and pauses the
  project if a signed-out visitor ever reaches the app. Never connect the repo to Vercel's
  git integration or relax the setting; both skip that check.
- `connector/` is the one thing meant to be reached by strangers, so it is a separate Vercel
  project holding none of the app, deployed only with `scripts/deploy_connector.py`. Every
  request without a token gets the same 401 before anything else about it is looked at,
  health and discovery paths included. Its database role can read stock and add suggestions,
  and no more (`connector/access.py`); a person accepting a suggestion in the app is what
  changes the pantry. Don't widen the role, add a tool that writes stock, or give the main
  app a token route.

`tests/test_app_shell.py` (`test_home_needs_no_cookie`, `test_account_pages_are_gone`) and
`tests/test_local_setup.py` (`test_serve_refuses_a_non_loopback_host`),
`tests/test_hosting.py`, `tests/test_deploy_vercel.py` and `tests/test_connector.py` pin this; don't delete or weaken
them.
