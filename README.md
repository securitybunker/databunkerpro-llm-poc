# databunkerpro-llm-poc

Keep LLM conversations free of PII, across turns and restarts.

[newmean-pii](https://github.com/newmean-ai/pii) finds personal data in text and replaces it with numbered
placeholders (`[PERSON_1]`). Its **vault** remembers which placeholder stands for which value, so the real values can
be put back into the model's answer. The vault lives in memory; newmean-pii leaves storing it to you.

This PoC stores it in **Databunker Pro**: every value becomes a Databunker **token**, and each conversation session
keeps a small index file that maps its placeholders to those tokens. The LLM sees only placeholders, the app's storage
sees only placeholders and token uuids, and the real values exist only inside Databunker Pro.

No changes to newmean-pii or Databunker Pro are needed: it uses newmean-pii's public `Vault(state)` /
`vault.to_json()` and Databunker Pro's token and file APIs through the official
[`databunkerpro`](https://pypi.org/project/databunkerpro/) Python SDK (0.1.9 or later).

## Architecture

```
                        ┌────────────────────── your app ───────────────────────┐
 "Call Alex Parker"  ─► │ ① load    session file → tokens → values → Vault      │
                        │ ② mask    newmean-pii: "Call [PERSON_1]"  ────────────┼──► LLM provider
                        │ ④ restore "I called [PERSON_1]" → "...Alex Parker"    │◄── ③ answer
                        │ ⑤ save    new values → tokens; write session file     │
                        └─────────────┬─────────────────────────────────────────┘
                                      │
                        ┌─────────────┴─ Databunker Pro ────────────────────────┐
                        │ tokens        7f3a2c1e-… → "Alex Parker"  (encrypted) │
                        │               91bc44d0-… → "+1 415 555 0134"          │
                        │ session file  vault-<app>-<sha256(session)>.json      │
                        │               [PERSON_1] → 7f3a2c1e-…  (no PII)       │
                        └───────────────────────────────────────────────────────┘
```

### From `[PERSON_1]` to a token

**Turn 1, new session.** `load()` finds no session file and returns an empty vault. newmean-pii masks the message:

```
"Call Alex Parker on +1 415 555 0134"  →  "Call [PERSON_1] on [PHONE_1]"
vault (memory):  [PERSON_1] = "Alex Parker",  [PHONE_1] = "+1 415 555 0134"
```

`save()` sends the values the session has not tokenized yet in one `TokenCreateBulk` call (`unique: true`,
`slidingtime: 30d`, `tags: ["llm-demo"]`) and gets a token uuid for each:

```
"Alex Parker"      → 7f3a2c1e-8872-d109-780b-5bcadb96ebd0
"+1 415 555 0134"  → 91bc44d0-4aeb-231c-daaf-2efd7bd2ae71
```

> [!NOTE]
> All new values of a turn are tokenized with **one** `TokenCreateBulk` request: a message with a name, a phone
> number and an email makes one call, not three. Values the session has already tokenized are not sent again.

Then it writes the session file, encrypted by Databunker Pro like any file, though it holds no PII anyway:

```json
{
  "format": 2,
  "newmean": "1.7.2",
  "session": "<sha256 of the session id>",
  "entries": [
    { "tag": "[PERSON_1]", "label": "PERSON", "token": "7f3a2c1e-8872-d109-780b-5bcadb96ebd0" },
    { "tag": "[PHONE_1]",  "label": "PHONE",  "token": "91bc44d0-4aeb-231c-daaf-2efd7bd2ae71" }
  ],
  "counters": { "PERSON": 1, "PHONE": 1 },
  "local": []
}
```

**Turn 2, maybe on another server.** `load()` reads the session file, resolves all its tokens in one call
(`BulkListUnlock` + `BulkListTokens`), keeps only tokens tagged `llm-demo`, and rebuilds the vault: `[PERSON_1]` is
"Alex Parker" again. When the user writes "Alex Parker" again, newmean-pii reuses `[PERSON_1]`. Only values new in this turn are sent to `TokenCreateBulk`.

Two ids, two jobs:

| | `[PERSON_1]` | `7f3a2c1e-…` |
|---|---|---|
| made by | newmean-pii, numbered per session | Databunker Pro |
| seen by | the LLM | your app (in the session file) and Databunker only |
| why | short (about 4 LLM tokens), easy for a model to copy, means nothing outside its session | stable identity for the value; resolves to the value only through Databunker |

The token uuid never reaches the LLM, so the provider cannot link the same person across sessions.

## Expiration

Two things expire, both with a **sliding** window (`slidingtime`, default `30d`):

- **Tokens.** A token's window restarts whenever it is used: when `load()` reads it (every turn of every session
  that holds it), and when `TokenCreateBulk` gets its value again (`unique` returns the existing token and resets its
  countdown). So a value stays alive as long as some conversation keeps using it, and disappears about 30 days
  after the last use.
- **Session files.** Every `save()` writes a new file, so a session's window restarts on every turn that changes it.
  `file_slidingtime` sets it apart from the tokens' window.

When a token has expired, `load()` leaves its placeholder out of the vault and lists it in `store.expired`. The
session's counters are kept, so `[PERSON_1]` is never given to a different value later; a new value gets the next
number. If the LLM still writes `[PERSON_1]`, it stays as written in the answer.

## The same value in different sessions

`unique: true` makes Databunker Pro keep **one token per value**:

```
session A:  [PERSON_1] → 7f3a2c1e-…  ┐
                                     ├─ the same token, "Alex Parker"
session B:  [PERSON_3] → 7f3a2c1e-…  ┘
```

- **Placeholders are per session.** "Alex Parker" can be `[PERSON_1]` in A and `[PERSON_3]` in B; the session file
  maps each to the same token.
- **One record, not one per session.** The value is stored once, which also keeps the record count down.
- **Shared life.** Either session using the token extends it for both.
- **Deleting a session never deletes tokens.** `store.delete()` removes only the session file, because another
  session may still hold the same token. Unused tokens expire on their own.

## Duplicates

| Duplicate | What happens |
|---|---|
| A value repeated in the same session | newmean-pii keeps one placeholder for it, also in other spellings (`ALEX PARKER`, full-width, NFD) |
| A value the session already tokenized | not sent to `TokenCreateBulk` again |
| A value another session tokenized | `TokenCreateBulk` returns the existing token (`duplicates`) and restarts its expiry |
| Identical session file content | Databunker Pro dedupes file content per user and returns the existing file. The session hash in the file keeps two sessions apart; an unchanged vault is not written again, and the store never deletes a file uuid that came back unchanged |

## Quickstart

```bash
docker run -p 3000:3000 -d --rm --name databunkerpro securitybunker/databunkerpro demo

cd python
pip install -e ".[example,test]"

python examples/chat.py                # Claude if ANTHROPIC_API_KEY is set, else an emulated LLM response
python examples/pipeline.py            # every stage: original, PII, masked, LLM answer, index, tokens, tagged tokens
python examples/pipeline.py --llm emulated   # no model is called: the reply repeats the placeholders it got
pytest -q                              # integration tests against the demo instance
```

Without an API key (and in CI) the LLM answer is **emulated**: no model is called, and the reply just repeats
the placeholders it received (`Noted, I'll follow up with [PERSON_1], [PHONE_1].`). That is enough to show the round
trip, masking, restoring and storing, but not how a real model handles placeholders; use `--llm claude` for that.

`DATABUNKER_URL` (default `http://localhost:3000`), `DATABUNKER_TOKEN` (default `DEMO`) and `DATABUNKER_TENANT`
(multi-tenant deployments only) point it at another instance. To reuse a client you already have, pass it in:
`DatabunkerClient(api=DatabunkerproAPI(...))`.

## Usage

```python
from newmean_pii import create_redactor
from databunker_vault import DatabunkerClient, DatabunkerVaultStore

client = DatabunkerClient()
redactor = create_redactor()

store = DatabunkerVaultStore(client, session_id="chat-42", app="support-bot")
vault = store.load()                                   # this session's vault, or an empty one
masked = redactor.redact(user_text, vault=vault).text  # send `masked` to the LLM
answer = vault.restore(llm_answer)                     # show `answer` to the user
store.save(vault)
...
store.delete()                                         # when the conversation is closed
```

## Identities

- **Service user.** Files in Databunker Pro belong to a user, so each `app` gets one service user (login
  `pii-vault-<app>`) that owns its session files. It is created on first use and its token is cached in memory.
- **File name.** `vault-<app>-<sha256(session_id)>.json`: any session id fits, and the id itself is not kept in the
  file metadata.
- **Token tag.** A store tags the tokens it creates `llm-demo` and reads back only tokens with that tag;
  `token_tag=` changes it. The tests use `llm-test`, so they never share tokens with the pipeline demo.
- **Permissions.** Resolving tokens uses `BulkListUnlock` + `BulkListTokens`, which needs bulk-read access.

## Limits

- **Records.** Each distinct value is one Databunker record (tokens count toward the license); session files do not.
- **Erasure by person.** Tokens are not linked to the person they describe. A "forget me" request has to find that
  person's tokens (a unique `TokenCreateBulk` of the value returns its uuid) and `TokenDelete` them; the sessions
  that held them then find them expired.
- **Each save is create + delete.** Databunker Pro has no file update call. A crash between the two leaves an extra
  copy; `load` reads the newest, and `delete()` removes every copy.
- **One writer per session.** Two processes saving the same session at once: the last save wins.
- **newmean-pii upgrades.** The store relies on newmean-pii's `Vault(state)` / `to_json()` format, and newmean-pii
  minor releases have changed behaviour before. Each session file records the newmean-pii version that wrote it;
  run the tests before moving to a new minor release.
- **Replays are not kept.** newmean-pii's record of the model's own answers is keyed by restored text (PII), so it is
  left out. The app should resend the model's earlier answers as the model wrote them, as `examples/chat.py` does.
- **Token type.** Every value is a `string` token; card numbers are not format-preserving `creditcard` tokens.
- **Detection is not perfect.** What newmean-pii does not find reaches the LLM as written.

## Layout

```
python/databunker_vault/client.py   the Databunker Pro calls it needs, on the databunkerpro SDK
python/databunker_vault/store.py    DatabunkerVaultStore: load / save / delete
python/examples/chat.py             three turns, each starting from a fresh process state
python/examples/pipeline.py         two turns, printing every stage and what Databunker stores
python/tests/test_store.py          integration tests
```

## License

MIT
