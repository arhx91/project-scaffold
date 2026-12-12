# 0021: v0.9.0, the mutation helper (2026-12-12)
## Context
The scaffold asks for mutation evidence on every new or changed test of code outside the slim paths. Until this release, an implementer did each mutation by hand. It edited the code, ran the tests, read the red output, restored the code, ran the tests green again, and wrote an evidence block. Each step is an agent turn, and each hand-written block can mismatch its run. In finance, a data task took 30 to 60 minutes, against 12 minutes for a pure-Python task. Item 19 Task 1 needed 21 manual dbt mutations and about 44 minutes of implementer time, coding included. In finance Tasks 5 to 7, 4 of the 12 Important findings were evidence mismatches. The slim paths (0020) took low-risk code out of the rule, but finance's dbt models compute money figures and stay on the full rules. This release takes the clerical loop off the implementer. The rule stays: every test is seen red against a break that the plan names.

- Source: backlog Hardening 43 (c) and its update of 2026-12-11. The finance debrief (`scaffold-defects.md`, lines 570, 583, 586 and 589-591). The brainstorm of 2026-12-12. Ruben approved the design `2026-12-12-mutation-helper-design.md` on 2026-12-12, after a review by a fresh Opus reviewer and a scoped re-review.
- The plan `2026-12-12-mutation-helper-plan.md` ran in eight tasks. Task 1 probed the dbt questions on both engines (`2026-12-12-mutation-helper-probe.md`). Tasks 2 to 7 built the guard check, the helper and the two runners, each with its own review. Task 8 (the texts) goes to the whole-branch review. The ledger `2026-12-12-mutation-helper-ledger.md` holds the rulings.
- The release moves no pin and adds no migration entry. It adds one seed path, `docs/scaffold/mutate-runner.lines`, and two owned paths, `scripts/scaffold/mutate.py` and `scripts/scaffold/mutate-runner.lines`. Each pack gets the fragment `mutate-runner.lines`.
## 0021-1: an owned helper runs the breaks that the plan names
### Choice
- `make scaffold-mutate SCAFFOLD_MUTATE=<name>` runs one break or several, in order. The owned stdlib script `scripts/scaffold/mutate.py` does the work. For each break, it applies the break and runs the named tests. Then it restores the file, runs the tests again, and writes the evidence block.
- A break is a search and replace: a file, the exact old text and the new text. The implementer copies the plan's breaks into `.review/mutations.md`. The plan names each break in the same form, so the plan review still checks that each test meets a break that can reach it.
- The helper writes a block under three conditions. Every named test went red with the break. Every named test passed after the restore. The guard's own evidence check accepts the block. A test that the output does not show makes the result "cannot tell": no block, exit 1. A test that stayed green is a plan defect, and the helper names it.
- An error counts as red. When the first red named test errored, the `red:` line starts with `error:`. A crash kills a mutant in classic mutation testing, and a broken dbt model reaches pytest tests as a fixture error.
- `SCAFFOLD_MUTATE_FULL=1` runs the full test command of every runner line once, to find every test that the break turns red. If the guard still accepts the block with a red test added, the block names that test. The helper prints the others with the reason it left each out.
- The helper never runs `git stash`, `git checkout` or `git restore`, because builds keep every change uncommitted. A lock and a backup in `.review/` cover a killed run. The guard fails while the lock exists, so a forgotten break never passes `make scaffold-ci`. `make scaffold-mutate-restore` puts the original text back.
- Hand-written blocks stay valid. The helper is a make target, so a project without the agent layer uses it the same way.

### Alternatives not taken
- An agent-layer skill with no code (design approach B). Nothing to maintain, but the agent turns and the evidence mismatches stay, and those are the cost to remove. Projects without the agent layer get nothing.
- mutmut for Python plus a separate dbt script (design approach C). mutmut 2.x applies its own generated mutants to disk and asks for a commit first (PyPI README, mutmut 2.1.0 and 2.4.5, not re-verified). Builds keep every change uncommitted. No dbt tool that mutates model code was found: deadcanary mutates data, not models. Two tools and two formats.
- A helper that generates breaks. The plan review checks that each test meets a break that can reach it, and a generated break has no plan line to check. The constitution omission now reads "No tool that generates breaks".

### Evidence that changes it
- Implementers keep writing blocks by hand after the release. Count them in the next finance debrief.
- Errors marked in blocks turn out to be mostly breaks that only stop compilation. Then the plan review rule tightens, or errors stop counting as red.
## 0021-2: the narrow-run doctrine ships with the helper
### Choice
- The Python doctrine says: run the narrowest command, the named tests, not the whole suite. The dbt doctrine says: run the mutated model's unit tests on their own, not `dbt build`. Both ship in this release.
- The sceptic's case: perhaps most of each dbt mutation is the fixture rebuild. Then the helper saves only agent turns and mismatches. These two doctrine lines, with no code, then win most of the time back. A stop rule decided between the two before any build task started.
- Ruben timed finance on 2026-12-12 (wall times, zsh `time`). One test with its fixture build took 14.7 s (T1). The whole pipeline test file took 662.5 s, 152 tests in 11 minutes (T2).
- The fix wave of item 19 took 57 minutes for 12 mutations, so 285 s each. Its run share is (2 × 14.7 + 662.5) / 285 = 243%. A share above 100% means that the assumption of one whole-file run per mutation is wrong. 12 runs of 11 minutes cannot fit in 57 minutes. So the wave likely ran a smaller file or a subset. This is an inference: the debrief does not say.
- Item 19 Task 1 (44 minutes for 21 mutations, so 126 s each, coding included) gives 2 × 14.7 / 126 = 23%. With narrow runs, about three quarters of each mutation is agent-side work. So the helper has a real share to remove.
- A whole-file run costs 45 times a single test. So the narrow-run line ships with the helper, not instead of it (design decision 13).

### Alternatives not taken
- The doctrine lines alone, no helper. The Task 1 numbers show that the runs are about a quarter of each mutation, so the doctrine alone leaves most of the cost.
- The helper alone, no doctrine lines. A helper that runs a whole file per break keeps the 45-fold cost, and full mode makes such runs easy.
- Parallel runs of independent mutations in copies of the tree. Out of scope: Ruben chose the whole loop first.

### Evidence that changes it
- A governing run share above about 80% in a new timing: then reconsider the helper against the parallel step.
## 0021-3: runner lines, with a project seed that wins
### Choice
- The core is pack-neutral. A runner line says how to run tests and how to read one result line per test: four fields separated by one TAB, the id pattern, the named command, the full command (or `-`) and the result regex. The format is a contract that project seeds write to.
- Each pack ships a default line in `template/packs/<pack>/mutate-runner.lines`, assembled into the owned `scripts/scaffold/mutate-runner.lines`. The Python line runs pytest with `-rA` and clears the marker and keyword filters. The dbt line runs `dbt_gates.py mutate-run`, which prints the same result format.
- The seed `docs/scaffold/mutate-runner.lines` starts with comments only. A seed line wins over the pack lines for the ids that its pattern matches. A seed line with the same id pattern, character for character, replaces the pack line whole, its full command included. A narrower pattern leaves the pack line in place, so full mode still runs the pack's full suite (ruling R20). A seed line whose full command is `-` runs no full suite of its own. So the pattern or a `-` stops a second full suite.
- Every command runs without `VIRTUAL_ENV`. It sets `PYTHONDONTWRITEBYTECODE=1`, because stale bytecode gave a false pass in finance Task 1. It sets `COLUMNS=10000`, because pytest shortens the summary message to the terminal width. Each command stops after `SCAFFOLD_MUTATE_TIMEOUT` seconds, default 1800.

### Alternatives not taken
- A runner per pack in the core. The core then names pack tools, and the guard test forbids that.
- No seed. Finance's fixture build then has no way in.

### Evidence that changes it
- Finance's seed line, the first real use of the format. If the four fields cannot express its fixture build, the format changes before more seeds depend on it.
## 0021-4: the dbt runner uses the team's own profile and builds nothing
### Choice
- `dbt_gates.py mutate-run` runs `dbt test --select <names>` in the dbt project that holds the broken file. It uses the same pinned dbt as the gates, and the packages already installed.
- It uses the team's own profile, as dbt unit tests normally do, on every adapter (design decision 11). It names no `--profiles-dir`. `SCAFFOLD_MUTATE_DBT_TARGET` names the target. When it is empty, dbt uses the profile's default target. The doctrine says that the runner runs small queries there, and warns that some teams point the default target at production.
- The probe found that a unit test needs its parent relations in the target, on both engines. The runner does not build them, because a build writes into the team's schema. After an error that says a parent is missing, it prints a `hint:` line with a `dbt build ... --empty` command for the parents. The target comes right after `build`, so a cut line never drops it (ruling R21).
- Full mode runs every unit test of the project (`dbt test --select test_type:unit`), not `dbt build`. When `tests:` names a data test, the named run selects it. Full mode never does.

### Alternatives not taken
- The placeholder profile of the gates. It exists for `dbt parse`, which never connects. A unit test runs queries, and it needs the warehouse that holds its parents.
- A runner that builds the parents itself. It writes into the team's target without a person reading the command first.

### Evidence that changes it
- The probe ran on DuckDB. Another adapter that runs a unit test without its parents, or that fails in a way the hint does not catch, changes the hint.
- A dbt release that stops after the first failed unit test on one engine. Then the dbt runner runs one test per command.
