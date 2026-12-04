"""Prints every stage of the pipeline: original text, detected PII, masked text, LLM answer, index file and Databunker tokens,
then every token tagged llm-demo.

    python examples/pipeline.py                # Claude if ANTHROPIC_API_KEY is set, else an emulated LLM response
    python examples/pipeline.py --llm claude   # always Claude
    python examples/pipeline.py --llm emulated # no model is called (as in CI)
"""
import argparse
import json
import time
import uuid

from chat import EMULATED_NOTE, pick_llm
from newmean_pii import create_redactor

from databunker_vault import DatabunkerClient, DatabunkerVaultStore
from databunker_vault.store import TOKEN_TAG

TURNS = [
    "Please call Alex Parker on +1 415 555 0134 and email alex@example.com about order 4471.",
    "Also send the invoice to Sarah Chen at sarah.chen@example.com and copy Alex Parker.",
]


def section(title):
    print(f"\n{'─' * 4} {title} {'─' * max(0, 70 - len(title))}")


def when(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def show_tokens(client, entries, started):
    unlock = client.api.bulk_list_unlock()["unlockuuid"]
    rows = {r["tokenuuid"]: r for r in client.api.bulk_list_tokens(unlock, [e["token"] for e in entries]).get("rows") or []}
    for e in entries:
        r = rows.get(e["token"])
        if r is None:
            print(f"  {e['tag']:<12} {e['token']}  (expired)")
            continue
        reused = "  ← existed before this run (shared token)" if r.get("creationtime", 0) < started else ""
        print(f"  {e['tag']:<12} {r['tokenuuid']}  {r['record']!r}{reused}")
        print(f"  {'':<12} sliding {r.get('slidingtime', 0) // 86400} days, "
              f"created {when(r.get('creationtime'))}, last used {when(r.get('lastusedtime'))}")


def show_tagged(client, session_tokens, limit=20):
    """First page of BulkListTokensByTag: every token the PoC created, from any session."""
    unlock = client.api.bulk_list_unlock()["unlockuuid"]
    resp = client.api.bulk_list_tokens_by_tag(unlock, TOKEN_TAG, 0, limit)
    rows = resp.get("rows") or []
    print(f"  {resp.get('total', len(rows))} tokens tagged {TOKEN_TAG!r}, showing {len(rows)}:")
    for r in rows:
        mark = "  ← this session" if r["tokenuuid"] in session_tokens else ""
        print(f"  {r['tokenuuid']}  {r['record']!r}{mark}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--llm", choices=["auto", "claude", "emulated"], default="auto")
    p.add_argument("--session", default=f"pipeline-{uuid.uuid4().hex[:8]}")
    p.add_argument("--keep", action="store_true", help="keep the index file in Databunker afterwards")
    args = p.parse_args()
    llm, emulated = pick_llm(args.llm)

    client = DatabunkerClient()
    redactor = create_redactor(size="medium")
    history = []
    started = int(time.time())
    print(f"session {args.session}, Databunker {client.url}")
    print(f"LLM: {EMULATED_NOTE if emulated else 'claude-opus-5-5'}")

    for i, text in enumerate(TURNS, 1):
        print(f"\n{'═' * 78}\nTURN {i}")
        store = DatabunkerVaultStore(client, args.session, app="pipeline-demo")
        vault = store.load()

        section("1. original text")
        print(text)

        result = redactor.redact(text, vault=vault)
        tags = {e.value: e.tag for e in vault.entries()}
        section("2. PII detected")
        for s in result.spans:
            value = text[s.start:s.end]
            print(f"  {s.label:<8} {value!r:<26} → {tags.get(value, '?')}")

        section("3. masked text sent to the LLM")
        print(result.text)

        history.append({"role": "user", "content": text, "masked": result.text})
        answer_masked = llm([{"role": m["role"], "content": m["masked"]} for m in history])
        answer = vault.restore(answer_masked)
        history.append({"role": "assistant", "content": answer, "masked": answer_masked})
        section("4. LLM answer (emulated, no model called)" if emulated else "4. LLM answer (claude-opus-5-5)")
        print(f"  raw      : {answer_masked}")
        print(f"  restored : {answer}")

        store.save(vault)
        index = json.loads(client.file_get(store.user_token, store.filename)["filedata"])
        section(f"5. index file in Databunker ({store.filename[:40]}...)")
        print(json.dumps(index, indent=2))

        section("6. tokens in Databunker")
        show_tokens(client, index["entries"], started)

    print(f"\n{'═' * 78}")
    section(f"7. all tokens tagged {TOKEN_TAG!r} (BulkListTokensByTag)")
    show_tagged(client, {e["token"] for e in index["entries"]})

    if not args.keep:
        store.delete()
        print("\n(index file deleted; tokens stay and expire on their own; pass --keep to keep the file)")


if __name__ == "__main__":
    main()
