# Internet research (P3 core)

Every mode can use the internet when the task's scope allows it. Two tools: `web.search` finds pages, `web.fetch` reads one. An answer may only state what a fetched page or an official registry record says, and the report links each sentence to the passage it rests on.

## Use

```sh
suar scope grant web --network                      # any public site
suar scope grant docs --network --host docs.python.org   # one site only
suar run --scope web --mode thinking "What is the current version of ruff on PyPI?"
suar run --scope web --mode deep_research "Compare ..."  # plans sub-questions, answers each
```

## How an answer is checked

1. Each passage returned by `web.fetch` gets a label for that task: `E1`, `E2`, ...
2. The model writes sentences that end with labels, for example `[E3]`.
3. Code, not the model, checks every sentence: the label exists, every number in the sentence appears in the cited passage, and the sentence shares enough words with it. A date may be reworded (`3 March 2026` for `2026-03-03`); a version may not be shortened.
4. Search result snippets are not evidence. A task that only searched cannot finish with claims; it ends PARTIAL.
5. One exception: a `packages` search asks the registry itself (PyPI, npm, crates.io). That answer is the registry's own record and can be cited directly.
6. Links in the report come from the stored sources. A link the model typed that matches no source is removed.
7. Deep Research must answer each planned sub-question with a cited line, or list it as unresolved. When two sources disagree, the report shows both.

## What leaves the machine, and what cannot

- Requests are GET only, with no cookies, no credentials in the address and no caller-chosen headers.
- The name is resolved once, every address is checked, and the connection goes to a checked address. Loopback, private, link-local and metadata addresses are refused, including through redirects and odd spellings (decimal, IPv4-mapped IPv6). A redirect from https to http is refused.
- A scope can limit the web to named hosts.
- Once the model has read anything private (a file, command output), a network request needs your approval, because the address could carry what it read. Reading one public page after another does not ask.
- Size, time and redirect limits apply to every response. Compressed responses are bounded by their decoded size.

## Search providers

Keyless public endpoints only: Wikipedia, Hacker News, GitHub, Stack Overflow, arXiv, Crossref and the package registries, chosen by topic. Your own SearXNG instance on loopback can be added with `network.searxng_url`. A provider that refuses or rate-limits is left alone for the time it asks for, and the next one is tried. Results are cached for 15 minutes; when every provider is down, a stale cached result is returned and marked stale. SUAR never scrapes around a refusal.

## Limits

- No JavaScript: pages that render in the browser return little or nothing. The browser tools cover those.
- General web search without SearXNG is narrow. Wikipedia and Hacker News are not a search engine.
- The check proves a sentence matches its passage. It does not prove the page is right.
- Injected text on a page can still shape the wording of an answer. It cannot cause a change or a send without your approval.

## Evidence

`tests/integration/test_research.py` runs against a local fixture site: 32 tests covering unsafe destinations, DNS answers, hostile responses, an untrusted certificate, extraction, provider fallback and cool-down, citation enforcement, conflicts, approval before private data can leave, host limits and budgets. `tests/hardware/test_research.py` asks the real model a live question.
