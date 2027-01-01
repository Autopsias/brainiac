# Log — Brainiac

## L1 · 2026-11-30 · vision · - · answer
Q: Is that read-back correct, with a vision for Brainiac only and not for the COS automation?
A: "yes"

## L2 · 2026-11-30 · vision · purpose · answer
Q: Do you take this line, change it, or reject it? (Draft: "Brainiac exists to give any AI assistant fast search over your own notes, with sources. The notes stay as plain files on your own disk.")
A: "I would change it a bit. Brainiac is supposed to be a local individual second brain to be used by any AI assistant. And is done to be a second brain that keeps notes, documents, emails, basically an AI assisted memory for an individual user with deep security measures and privacy."

## L3 · 2026-11-30 · vision · purpose · accept
P: Brainiac owns the user's memory store and the decision of what each AI assistant may read from it.
A: "take it"

## L4 · 2026-11-30 · vision · principles · accept
P: Principle heading: "Your files are the memory; everything else can be rebuilt."
A: "take it"

## L5 · 2026-11-30 · vision · principles · answer
Q: In your words, what does this principle commit Brainiac to, and what does it refuse?
A: "Brainiac does keep all of its contents within the vault. It doesn't index or use things outside of its vault. Brainick also has the notion of what is updated and what is current and always gives preference to the more current things unless the AI assistant is looking for historical details."

## L6 · 2026-11-30 · vision · principles · accept
P: Principle 2 heading: "The current version wins; history stays available on request." (as its own principle, not under principle 1)
A: "whatever you recommend, but the sentence is ok"

## L7 · 2026-11-30 · vision · principles · accept
P: Brainiac never deletes an older version to make the current one win.
A: "take it"

## L8 · 2026-11-30 · vision · principles · answer
Q: Candidate 3: "Nothing reaches an AI unless its label allows it." Do you take this principle, reword it, or drop it?
A: "I mean I'm okay with security, but we shouldn't lose the idea that this is meant to be a personal individual second brain. That means that everything is in the vault should be able to be used by that individual. So as long as the AI is the individual's AI, it should be able to use all the content inside of it. What we need to be careful with is if we want to export that content to some other AI that is not the individual's."

## L9 · 2026-11-30 · vision · principles · accept
P: Principle 3 heading: "Your own AI sees everything; content that leaves for another AI is guarded."
A: "take it"

## L10 · 2026-11-30 · vision · principles · accept
P: Principle 4 heading: "Any assistant, no lock-in."
A: "tak eit"

## L11 · 2026-11-30 · vision · principles · answer
Q: In your words, what does "any assistant, no lock-in" commit Brainiac to, and what does it refuse?
A: "It refuses to be locked into a single LLM provider and it requires that Brainiac can work via MCP or any other means with any LLM provider, with any LLM with any assistant."

## L12 · 2026-11-30 · vision · principles · accept
P: Principle 5 heading: "The boring minimum."
A: "take it"

## L13 · 2026-11-30 · vision · principles · answer
Q: In your words, what does "the boring minimum" commit Brainiac to, and what does it refuse?
A: "It means that every functionality is designed in a way that can achieve its and fulfill its objective without additional complication. It means that we are feature risk feature rich, but simplicity is always at the heart of the development and implementation."

## L14 · 2026-11-30 · vision · principles · answer
Q: Test case 1 (Brainiac searches the files in the Documents folder where they are, without copying them into the vault): is it out, or in only if a condition holds?
A: "in"

## L15 · 2026-11-30 · vision · principles · correct
Supersedes: L14
Q: Do you take this new line for principle 1 ("Brainiac indexes and uses only its vault and the folders that the user registers with it."), change it, or reject it?
A: "Not what I want. I want to keep the vault as the only place where Brainiac can search and ingest. I don't want any other folders. If you want files to get touched by Brainiac, you need to ingest them. That's it."

## L16 · 2026-11-30 · vision · principles · answer
Q: Test case 2 (a colleague connects their own AI assistant to your vault, with read access to notes labelled Internal or lower): is it in, out, or in only if a condition holds?
A: "Not sure if it's in or out, but that should never be admissable"

## L17 · 2026-11-30 · vision · principles · answer
Q: Test case 3 (a newer ingested email contradicts a recorded decision, and a change makes Brainiac treat the newer email as the current answer): is it in, out, or in only if a condition holds?
A: "It's a good test but obviously if a decision has been made and something new comes up that refutes that decision that decision needs to be reconfirmed by the user, not accepted by the new data just like that."

## L18 · 2026-11-30 · vision · principles · answer
Q: Test case 4 (a useful feature works only in Claude Code; making it work everywhere takes three times the code): is it in, out, or in only if a condition holds?
A: "It's a good case. If the functionality is key, then we should apply that to the other different LLM providers via MCP or something. If it's not key, maybe we go for simplicity."

## L19 · 2026-11-30 · vision · principles · answer
Q: Test case 5 (your AI puts the names of your projects and partners from the vault into a web search, for better results): is it in, out, or in only if a condition holds?
A: "in"

## L20 · 2026-11-30 · vision · principles · correct
Supersedes: L19
Q: Which ruling do you mean for test case 5: in (any vault name may go into a web search), in only if (only names labelled Public), or out?
A: "in only if Label is public or is something that it cannot be easily identifiable outside. It doesn't have context."

## L21 · 2026-11-30 · vision · principles · answer
Q: Test case 6 (remove the signed write chain, because the user is the only user and the chain adds work to each release): is it in, out, or in only if a condition holds?
A: "I don't understand the test case, but in essence we shouldn't have keys on macOS. it should be independent from the OS. And we should definitely have security as one of our major objectives."

## L22 · 2026-11-30 · vision · principles · answer
Q: Do you keep the seals (out), remove them (in), or keep them only if a condition holds?
A: "Not sure if this would pass the cybersecurity team. We probably need it so that we have defenses against prompt injection."

## L23 · 2026-11-30 · vision · principles · accept
P: Principle 6 "Security is a major objective", with lines "Brainiac keeps the defences that detect a silent change to a note, such as a change made through prompt injection." and "Brainiac's security does not depend on the operating system; for example, it keeps no keys in the macOS key store."
A: "looks ok"

## L24 · 2026-11-30 · vision · principles · answer
Q: Test case 7 (a paid cloud search service ranks results better; Brainiac sends each question and the top 20 passages to it, with an API key): is it in, out, or in only if a condition holds?
A: "I'm a bit confused, but this is the way that it works right now, isn't it? The local model is only for embedding, not for searching. Searching I believe uses an external model which is okay to use any model for that as long as it's approved by the user."

## L25 · 2026-11-30 · vision · principles · answer
Q: Is test case 7 "in only if the user approves the cloud service", or do you want to keep the search fully local (out)?
A: "So there's several degrees to search. So embedding and ranking are indeed local models, which is good because it reduces cost. But the effective search is done by the external model, isn't it? So I'm not sure what you're asking about."

## L26 · 2026-11-30 · vision · principles · answer
Q: May Brainiac send its embedding or ranking step to a cloud service that you approve (in only if), or must those steps stay local (out)?
A: "in only if"

## L27 · 2026-11-30 · vision · scope · answer
Q: Test case 8 (bring the Chief-of-Staff email automation back into Brainiac, because email is part of the memory): is it in, out, or in only if a condition holds?
A: "So the chief of staff is indeed in a different repo, and a lot of brainiac users might not have the chief of staff. So Brainak needs to work well without the chief of staff, but if the chief of staff is able to ingest emails into brainiac that should work as well."

## L28 · 2026-11-30 · vision · scope · accept
P: Brainiac is not a shared or team knowledge base; each vault belongs to one person.
A: "take it"

## L29 · 2026-11-30 · vision · scope · accept
P: Brainiac is not a cloud service: it runs no server and keeps no index in the cloud.
A: "take it"

## L30 · 2026-11-30 · vision · alignment-test · accept
P: A change aligns when it keeps the memory inside the vault, lets the user's own AI use all of it, prefers what is current without overturning a decision on its own, keeps key functions open to any provider, and adds no complication beyond its objective.
A: "aligns"

## L31 · 2026-11-30 · vision · alignment-test · accept
P: A change is resisted when it reads outside the vault, sends identifiable content to an AI or service the user has not approved, ties a key function to one provider, weakens a security defence, or adds complication beyond its objective.
A: "take it"

## L32 · 2026-11-30 · vision · principles · answer
Q: A. What is a "key function"? A1: add one line that defines it; A2: leave it to judgment, case by case.
A: "A2"

## L33 · 2026-11-30 · vision · principles · answer
Q: B. Web-search condition "cannot easily be identified outside": B1: keep the wording; B2: cut it to "only if its label is Public".
A: "B1"

## L34 · 2026-11-30 · vision · principles · answer
Q: C. Keys and the operating system: C1: the key store works the same way on every operating system, for example a key file that Brainiac protects itself; C2: Brainiac never uses an operating system's key store.
A: "C1"

## L35 · 2026-12-18 · review · requirements · accept
P: R1 (built; see SPEC.md) is one of your requirements.
A: "R1 tiered CI tests"

## L36 · 2026-12-18 · review · requirements · accept
P: R2 (built; see SPEC.md) is one of your requirements.
A: "R2 honest quality checks"

## L37 · 2026-12-18 · review · requirements · accept
P: R4 (built; see SPEC.md) is one of your requirements.
A: "R4 retrieval watch"

## L38 · 2026-12-18 · review · requirements · accept
P: R5 (built; see SPEC.md) is one of your requirements.
A: "R5 agentic eval"

## L39 · 2026-12-18 · review · requirements · accept
P: R7 (built; see SPEC.md) is one of your requirements.
A: "R7 dead skills removed"

## L40 · 2026-12-18 · review · requirements · accept
P: R8 (built; see SPEC.md) is one of your requirements.
A: "R8 coherent docs"

## L41 · 2026-12-18 · review · requirements · accept
P: R13 (built; see SPEC.md) is one of your requirements.
A: "R13 nightly in Python"

## L42 · 2026-12-18 · review · requirements · accept
P: R14 (built; see SPEC.md) is one of your requirements.
A: "R14 Asdrubal relay"

## L43 · 2026-12-18 · review · requirements · accept
P: R16 (built; see SPEC.md) is one of your requirements.
A: "R16 domain subpackages"

## L44 · 2026-12-18 · review · requirements · accept
P: R17 (built; see SPEC.md) is one of your requirements.
A: "R17 typed services"

## L45 · 2026-12-18 · review · requirements · accept
P: R18 (built; see SPEC.md) is one of your requirements.
A: "R18 no path hacks"

## L46 · 2026-12-18 · review · requirements · accept
P: R19 (built; see SPEC.md) is one of your requirements.
A: "R19 type debt burned"

## L47 · 2026-12-31 · vision · purpose · accept
P: Brainiac is for a person without technical training: after setup, routine use needs no manual maintenance, and it asks only for a decision or an action.
A: "A1"

## L48 · 2026-12-31 · vision · principles · accept
P: Principle 1 heading: "Your files are the memory; the search index can be rebuilt." New line: "The keys and the audit chain stay outside the vault; Brainiac cannot rebuild them, so they need their own copy."
A: "B1"

## L49 · 2026-12-31 · vision · principles · accept
P: Brainiac sets no read limit of its own for the user's assistant; the data rule of that assistant applies, and the user can still set a limit.
A: "C1"

## L50 · 2026-12-31 · vision · principles · accept
P: Brainiac keeps all of the memory within the vault.
A: "D1"

## L51 · 2026-12-31 · vision · principles · accept
P: Brainiac's part in security is the way in, which is the documents that it stores; websites and email belong to the assistant, and Brainiac does not promise to close them.
A: "E1"

## L52 · 2026-12-31 · vision · principles · accept
P: An assistant that the user works with is the user's own AI, also when an employer supplies it.
A: "F1"

## L53 · 2026-12-31 · vision · - · answer
Q: G. Do you accept the length of 873 words against a template limit of 700? G1 keep it; G2 remove lines one by one.
A: "G1"

## L54 · 2026-12-31 · vision · - · answer
Q: H. Do you close the vision as final, with the E and B lines as they are? H1 close it; H2 change a line first.
A: "HH1"
