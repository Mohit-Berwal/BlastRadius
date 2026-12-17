# Agent eval results

_20 of 20 randomly sampled cases (seed 0), `command-a-plus-05-2026`, run 2026-12-17. 95% bootstrap interval in brackets._

| | right file ranked 1st | in top 3 | in top 5 | share of changed files in top 5 |
|---|---|---|---|---|
| search alone, same cases | 70% (50%-90%) | 90% (75%-100%) | 95% (85%-100%) | 90% (78%-99%) |
| investigation agent | 90% (75%-100%) | 100% (100%-100%) | 100% (100%-100%) | 86% (75%-95%) |

The agent listed 1.6 files per case on average and used 13.0 model calls. 0 reports had a citation that failed the check.

| Case | Agent's files | Files the fix changed | 1st right |
|---|---|---|---|
| pallets/flask #4777 CLI flask run describes that uses --debug to enable debugger and reloa | src/flask/cli.py | src/flask/cli.py | yes |
| pallets/flask #5895 change default redirect code to 303 | src/flask/helpers.py, src/flask/sansio/app.py, src/flask/blueprints.py, src/flask/testing.py | src/flask/helpers.py, src/flask/sansio/app.py | yes |
| pallets/flask #4948 [docs] clarify that Blueprint.before_request is not for all requests | src/flask/blueprints.py | src/flask/blueprints.py, src/flask/scaffold.py | yes |
| pallets/flask #4349 Slow json loading under pypy | src/flask/json/__init__.py, src/flask/wrappers.py | src/flask/json/__init__.py | yes |
| pallets/flask #4715 remove ability to toggle lazy/eager loading | src/flask/cli.py | src/flask/app.py, src/flask/cli.py | yes |
| pallets/flask #5107 `session_transaction` fails because it's calling `_update_cookies_from | src/flask/testing.py | src/flask/testing.py | yes |
| encode/httpx #2666 httpx 0.24 documentation issue for netrc support | httpx/_auth.py | httpx/_auth.py | yes |
| encode/httpx #1833 Some URLs with unescaped query strings cannot resolve relative redirec | httpx/_urls.py, httpx/_client.py | httpx/_urls.py | yes |
| pallets/flask #4756 "removed" misspelled in deprecation warning | src/flask/globals.py | src/flask/globals.py | yes |
| pallets/flask #5004 Flask routes to return domain/sub-domains information | src/flask/cli.py, src/flask/blueprints.py | src/flask/cli.py | yes |
| encode/httpx #2462 Breaking drop of URL.raw in patch release 0.23.1 | httpx/_urls.py, httpx/_models.py | httpx/_types.py, httpx/_urls.py | yes |
| encode/httpx #2810 ASGI `raw_path` scope key should not include the query string portion. | httpx/_urls.py, httpx/_transports/asgi.py | httpx/_transports/asgi.py | no |
| pallets/flask #4605 deprecate `before_first_request` | src/flask/app.py, src/flask/blueprints.py, src/flask/scaffold.py | src/flask/app.py, src/flask/blueprints.py | yes |
| pallets/flask #5084 Cannot import Markup from flask | src/flask/__init__.py | src/flask/__init__.py | yes |
| pallets/flask #4459 `flask run` rejects `--key foo.pem --cert foo.cert` | src/flask/cli.py | src/flask/cli.py | yes |
| pallets/flask #4732 Flask 2.2.0 not compatible with flask-mongoengine 1.0.0 | src/flask/json/__init__.py, src/flask/json/provider.py | src/flask/app.py, src/flask/blueprints.py, src/flask/json/provider.py, src/flask/scaffold.py | no |
| pallets/flask #5628 dotenv file arg should take precedence over default dotenv files | src/flask/cli.py | src/flask/cli.py | yes |
| pallets/flask #4460 `click.get_current_context()` returns `None` after reload | src/flask/cli.py | src/flask/cli.py | yes |
| pallets/flask #5391 Flask 3.0.1 breaks path-separated command line arguments | src/flask/cli.py | src/flask/cli.py | yes |
| pallets/flask #2836 request points to wrong object in debugger when threading is enabled | src/flask/ctx.py, src/flask/app.py, src/flask/wrappers.py | src/flask/app.py, src/flask/ctx.py, src/flask/scaffold.py, src/flask/testing.py | yes |
