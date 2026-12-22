# Authenticated workflow: heal a selector behind a login, in the same session

A Playwright script (`run.py`) that does what snapshot mode exists for. It logs in to the demo-target (a fictitious bank),
clicks through to the account statement and reads two values with selectors of its own. While it is still logged in, the
demo-target ships layout v2, the selectors break, and the script asks selfheal for new ones **by sending the HTML of its own
page** (never credentials or cookies). It validates the answer on the live page and keeps going, **without logging in again**.

```
login -> account -> statement   read with v1 selectors   (no selfheal call)
          layout v2 + reload    selectors break -> client.heal() -> read again (same session, same cookie)
          reload                healed selectors remembered   (no selfheal call)
```

The two fields use `description` + `expect`: `balance` (`near_text: "Saldo"` plus a currency pattern) and
`second_installment` (a purely positional description, "the second instalment in the list"). The currency symbol sits in its
own element and the attribute names are neutral on purpose, so the labels are what identify a value.

## Prerequisites

- Stack up and provisioned: `make up`, `make tf-local-apply`, `make worker-up`.
- An LLM for the worker in `.env`: a real one (`LLM_PROVIDER=gemini|groq` + key) or `LLM_PROVIDER=replay` (offline; the
  recorded answers cover exactly the fields of this example, `balance`, `second_installment`, `credit_limit`, `investments`).
- Playwright and Chromium for the script: `python -m playwright install chromium` (on Linux, `--with-deps` installs the system
  libraries).
- `SELFHEAL_API_URL` and `SELFHEAL_API_KEY` from the environment or the repo `.env` (flags `--api-url` / `--api-key` win);
  get the URL with `terraform -chdir=infra/terraform/envs/localstack output -raw function_url`.
- The demo-target as **the browser** reaches it: `$SELFHEAL_DEMO_URL`, else `http://localhost:${DEMO_TARGET_PORT:-8080}`
  (`--demo-url`). The worker never opens it: in snapshot mode it only sees the HTML the script sends.
- Layout rotation must be off (`POST /admin/rotation {"every_s": 0}`): the script switches layouts itself.

## Run

```bash
make scenario-auth                                 # headless
python examples/authenticated_workflow/run.py --headed    # watch the browser
make test-examples                                 # unit tests (no network, no browser, no Docker)
make test-examples-browser                         # end to end in process: Chromium + demo-target + ingest + worker (moto, replay)
```

Windows: `.\tasks.ps1 scenario-auth`.

## Output

One block per step on stdout, JSON logs (with `trace_id`) on stderr. The values are the demo-target's fictitious ones.
Illustrative sample (not a measurement):

```text
[1/6] log in
      logged in as the fictitious user  0.6s
[2/6] click through to the statement
[3/6] read the statement (layout v1, the script's own selectors)
      balance             R$ 1.234,56  healed: no   (current selector worked)  0.0s
      second_installment  R$ 245,50    healed: no   (current selector worked)  0.0s
[4/6] the site ships layout v2; the page is reloaded, the session stays
      balance             R$ 1.234,56  healed: YES  (LLM proposed a new selector) job=01J...  2.6s
      second_installment  R$ 245,50    healed: YES  (LLM proposed a new selector) job=01J...  2.4s
[5/6] reload and read again: the healed selectors are remembered
      balance             R$ 1.234,56  healed: no   (current selector worked)  0.0s
      second_installment  R$ 245,50    healed: no   (current selector worked)  0.0s
[6/6] same session?
      logins performed by this run: 1   session cookie unchanged: True
result: OK  (one login, selectors healed in the same session)
```

The exit code is 0 only if every expectation holds: the right values, no heal before the switch, a heal after it, no heal on
the reload that follows, **exactly one login** counted by the demo-target (`GET /admin/logins`) and an unchanged session
cookie. The layout the demo-target had before the run is restored at the end, also on errors.

## Running it twice: the shared selector store

Selectors are stored per `domain` + `page_type` (`localhost` + `statement`) and shared by every client, so a second run meets
what the first one left. The v1 reads never call selfheal, so the store is never seeded with v1 selectors. At the heal step:

| The store holds | What happens | Report |
|---|---|---|
| nothing (first run) | cache miss, the LLM proposes, the validator checks, v2 selectors are promoted | `healed: YES` |
| the v2 selectors (second run) | they already fit the page: the job succeeds with **no LLM call**; you still get the selectors | `healed: no (selector from the shared store...)` |
| v1 selectors, or any that do not fit the page | they fail on the snapshot, the LLM proposes, v2 selectors are promoted | `healed: YES` |
| an older selector that fits the page again (a layout seen before), or one a concurrent job just promoted | the job is `HEALED` but the LLM is not called | `healed: no (selector reused from the shared store, no LLM call)` |

Both outcomes pass. To see the first row again, use a fresh stack (`make down && make up`) or another `--demo-url` host name.
