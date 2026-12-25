# SousChef — project rules

This file is published with the repo. Personal or machine-specific notes go in the
gitignored `CLAUDE.local.md`, which Claude Code loads right after it.

## Deploy every finished change

Once a change is committed, pushed and green in CI, put it live without asking:

- `pyrun python scripts/deploy_vercel.py`. It backs up the hosted kitchen, migrates it, and
  checks the result.
- `pyrun python scripts/deploy_connector.py` as well, when the change touches `connector/` or
  anything it imports.

Ask first only when the deploy could lose what a kitchen holds: a migration that drops,
overwrites or merges stored rows or columns, replacing the hosted database, or a backup that
failed. The connector's access rules below are not loosened by a deploy.

## A typed name is one whole food

Orange juice is not oranges, and canned, dried, ground, cooked or mashed is usually another food
than fresh. `match_exact` reads what a person or an AI typed and never drops a word that changes
the food; `match` reads recipe lines, where "2 cups cooked rice" is rice to buy. When unsure,
match nothing: asking is cheap and wrong stock is silent. A look-alike people really buy gets
its own entry in `data/seeds/ingredients.json`, not an alias on its neighbour.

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
