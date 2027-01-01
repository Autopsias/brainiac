---
template: vision
template_version: "1.0"
title: Brainiac vision
status: final
path: freeform
created: 2026-11-30
updated: 2026-12-31
log: docs/spec/log.md
---
# Brainiac vision

## Purpose
Brainiac is a local, individual second brain that any AI assistant can use. [L2]
It keeps one person's notes, documents and emails as an AI-assisted memory, with deep security and privacy. [L2]
It serves one individual user. [L2]
Brainiac is for a person without technical training: after setup, routine use needs no manual maintenance, and it asks only for a decision or an action. [L47]
Brainiac owns the user's memory store and the decision of what each AI assistant may read from it. [L3]

## Principles
### Your files are the memory; the search index can be rebuilt
Brainiac keeps all of the memory within the vault. [L4][L5][L50]
Brainiac does not index or use anything outside its vault. [L5][L15]
The vault is the only place where Brainiac searches and ingests; it uses no other folder. [L15]
To let Brainiac touch a file, you ingest it into the vault. [L15]
The keys and the audit chain stay outside the vault; Brainiac cannot rebuild them, so they need their own copy. [L48]

### The current version wins; history stays available on request
Brainiac knows what is updated and what is current. [L5][L6]
It always gives preference to the more current things, unless the AI assistant is looking for historical details. [L5]
Brainiac never deletes an older version to make the current one win. [L7]
New data that refutes a decision never replaces that decision on its own; the user reconfirms or changes the decision. [L17]

### Your own AI sees everything; content that leaves for another AI is guarded
Everything in the vault can be used by the individual who owns it. [L8]
As long as the AI is the individual's own AI, it can use all the content in the vault. [L8]
An assistant that the user works with is the user's own AI, also when an employer supplies it. [L52]
Brainiac is careful when content is exported to an AI that is not the individual's. [L8]
Another person's AI is never admitted to the vault, at any label. [L16]
Brainiac sets no read limit of its own for the user's assistant; the data rule of that assistant applies, and the user can still set a limit. [L49]
Vault content goes into a web search only if its label is Public, or if it cannot easily be identified outside, because it carries no context. [L20][L33]
Brainiac's embedding and ranking steps run locally; a step moves to a cloud service only if the user approves that service. [L24][L26]

### Any assistant, no lock-in
Brainiac works, via MCP or any other means, with any LLM provider, any LLM and any assistant. [L10][L11]
Brainiac refuses to be locked into a single LLM provider. [L11]
A key function reaches every provider, via MCP or another means; what counts as key is judged case by case. [L18][L32]
A function that is not key may stay with one assistant, for simplicity. [L18]

### The boring minimum
Every function is designed to fulfil its objective without additional complication. [L12][L13]
Brainiac is feature rich, but simplicity is always at the heart of its development and implementation. [L13]

### Security is a major objective
Brainiac's part in security is the way in, which is the documents that it stores; websites and email belong to the assistant, and Brainiac does not promise to close them. [L51]
Brainiac keeps the defences that detect a silent change to a note, such as a change made through prompt injection. [L22][L23]
Brainiac's security does not depend on the operating system; its key store works the same way on every operating system. [L21][L34]

## Scope
The Chief-of-Staff email automation lives in its own repository, not in Brainiac. [L27]
Brainiac works well without the Chief-of-Staff, because many Brainiac users do not have it. [L27]
When the Chief-of-Staff ingests emails into Brainiac, that works too. [L27]
Brainiac is not a shared or team knowledge base; each vault belongs to one person. [L16][L28]
Brainiac is not a cloud service: it runs no server and keeps no index in the cloud. [S1][L29]

## Alignment test
A change aligns when it keeps the memory inside the vault, lets the user's own AI use all of it, prefers what is current without overturning a decision on its own, keeps key functions open to any provider, and adds no complication beyond its objective. [S7][L30]
A change is resisted when it reads outside the vault, sends identifiable content to an AI or service the user has not approved, ties a key function to one provider, weakens a security defence, or adds complication beyond its objective. [S8][L31]

## Sources
| Id | Source | Location | Date |
|---|---|---|---|
| S1 | README, opening and "Why" | README.md | 2026-11-30 |
| S2 | Programme specification, "Outcome" and "Boundaries" | SPEC.md | 2026-11-30 |
| S3 | Recent commit history of this branch | git log | 2026-11-30 |
| S4 | Project conventions contract | AGENTS.md | 2026-11-30 |
| S5 | Owner ruling: do not over-engineer this project | memory/dont-over-engineer-this-project.md | 2026-11-30 |
| S6 | Session handoff: COS extraction removed 728 files | vault/.brain/memory/handoff.md | 2026-11-30 |
| S7 | Merged change: release 0.22.0, core without COS | commit 735cbeb2 | 2026-11-30 |
| S8 | Refused change: capture-corpus hardening cut back (ruling 2026-08-02) | memory/dont-over-engineer-this-project.md | 2026-11-30 |
