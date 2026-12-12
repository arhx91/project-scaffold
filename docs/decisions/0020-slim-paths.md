# 0020: the slim-paths release (2026-12-11)
## Context
The scaffold asks for mutation evidence on every new or changed test. In finance, development became slow. Item 19 Task 1 needed 21 manual dbt mutations and about an hour of implementer time. Its final fix wave needed 57 minutes for 12 mutations. Ruben asked for a lighter tier of the testing rules for low-risk work, and he asked that it be easy to use. This release adds that tier for code that the project declares low-risk. The gates and `/isolated-review` do not change.

- Source: backlog Idea 40 and Hardening 43 (c). Ruben's decision of 2026-12-06 in the finance debrief (`scaffold-defects.md:591`), and the brainstorm of 2026-12-11. Ruben approved the design `2026-12-11-slim-paths-design.md` on 2026-12-11, after one review by a fresh Opus reviewer.
- The plan `2026-12-11-slim-paths-plan.md` ran in six tasks. Task 1 (the guard) and Task 2 (`review-diff.sh`) each had their own review and one fix round. Tasks 3 to 5 (the seed, the rules texts and the skills) had one group review and one fix round. That round also changed the managed PR template checkbox and the rubric seed, because both still asked evidence for every test. Task 6 (the release texts) goes to the whole-branch review. The ledger `2026-12-11-slim-paths-ledger.md` holds the rulings and the parked minor findings.
- The release moves no pin and adds no migration entry. It adds one seed path, `docs/scaffold/slim-paths.lines`, and one owned path, `scripts/scaffold/guard-test-paths.lines`. Each pack gets the fragment `guard-test-paths.lines`.
## 0020-1: a project-owned file decides the tier
### Choice
- The seed `docs/scaffold/slim-paths.lines` lists the kinds of code that get the slim rules. An entry is a pattern, whitespace, then `why: <reason>`. Code that no entry names keeps the full rules.
- Code in a slim path needs no mutation evidence. The gates and `/isolated-review` still apply. Constitution rule 2 states the exception and keeps `Enforced by: review`.
- The file is a seed, so the project owns it after the first render. `scripts/scaffold/**` is owned and cannot hold it. When the file is missing, a plain template update creates it. So the release needs no migration.
- The seed holds comments only. A missing or empty file gives the same pass and fail results as v0.8.0. The default stays full, so a forgotten entry costs time, never a missed check.
- A pattern is a git glob pathspec from the repository root (`:(glob)` magic). `*` stays inside one folder, and `**` crosses folders. The guard removes the `GIT_*_PATHSPECS` variables before it calls git, as `secret-scan.sh` does. `GIT_LITERAL_PATHSPECS=1` turns the glob off without a word.
- The tier is available for `personal` and `client` projects. Each entry is opt-in and passes review, so a client team decides it in its own review. The design names this as Claude's call, for Ruben to check.

### Alternatives not taken
- The file and the mutation helper in one release (design approach B). Only the helper cuts the dbt cost, because the dbt models of finance compute money figures and stay on the full rules. The helper needs probes on both dbt engines. With both in one release, a field result cannot tell which part caused it. The helper is the next design (Hardening 43 (c)).
- Wording only, no file (design approach C). The reviewer then judges low risk case by case. It is the cheapest to build. But nobody knows the tier before the review, the implementer decides it, and the guard cannot show it. So it fails the "easy to use" requirement.
- No slim tier at all, the sceptic's case. The cost is mostly the mechanics of dbt mutations, not the rule. One chart-kit task with pure-Python mutations took 12 minutes, and data tasks took 30 to 60 minutes. The rule also found defects in code that looked harmless: the `count_if` NULL pass, a test that dbt dropped, and ratio checks never seen red. After Ruben's Minor ruling, evidence caused no fix round in finance v0.1 Tasks 8 and 9.
- The tier still goes ahead. Presentation code, templates and prose are a real share of the work, and a mutation per test buys little there. Every entry carries a reason that the reviewer reads, and the tier is cheap to build.

### Evidence that changes it
- A defect found later in a slim path, of a kind that a mutation catches. One case: narrow that pattern. Two cases in one project: reconsider the tier.
- Slim tasks are not faster. Measure the wall time of finance tasks that touch only slim paths, before and after. No gain means that the tier is not worth its rules.
- Most new code lands in full paths, so the tier saves little. This is the expected result for finance, where the helper is the main fix.
## 0020-2: three classes, and a test file needs no evidence of its own
### Choice
- Every changed file gets a class by its path. A path in `scripts/scaffold/guard-test-paths.lines` is a test. A path in `docs/scaffold/slim-paths.lines` is slim. Every other file is full. A test path wins over a slim path.
- A change that edits files in the full class needs evidence. Tests are the evidence, so a test file needs none of its own. A change to a slim module and its test needs no evidence.
- Each pack names its test paths in the fragment `guard-test-paths.lines`, as packs already name their exempt paths. The Python pack names `tests/**`. The dbt pack names the `tests/**` folder of each dbt project, for its singular data tests. A dbt unit test sits in the model YAML under `models/`, so it counts by the path of the model.
- Cost: a change that edits only tests needs no evidence either. That is the practical rule of v0.8.0 too, because a mutation breaks code, not a test.

### Alternatives not taken
- An extra slim entry for the tests of slim code. The file gets longer, and the test paths of the packs already mark these files.

### Evidence that changes it
- A defect that a change to tests only let through. The design accepts this cost, so a real case reopens it.
## 0020-3: the guard shows the tier, and review enforces the rule
### Choice
- `make scaffold-guard` prints one tier line, for example `tier: 3 slim, 2 full, 4 test`. Without a base, it prints `tier: not computed (<reason>)`.
- The guard takes the changed files from `inputs.changed`, the change set of the gates.
- The guard checks the file. It fails on a line without `why:` or with an empty reason. It also fails on a pattern that git refuses, that starts with `:`, or that matches every file. Each error names its fix, for example `slim-paths.lines:3: add why: <reason> after the pattern`.
- A pattern that starts with `:` is an error. Under `:(glob)`, git matches nothing for it and exits 0, so it fails without a word (probe 2026-12-11).
- An entry that matches no file yet gives a note, not an error. A plan can add the entry before the code.
- A change can edit `slim-paths.lines` and cover files that existed before. Then the tier line adds `slim-paths.lines moves <n> existing files to slim`. Files that the change adds do not count. The guard gives a note, not an error. The reviewer reports it as a finding, except in the change that adopts the scaffold.
- `guard.py --tier` prints the tier line and the errors of the file only. It runs no id check, no suppression scan and no ratchet, so it is fast. It exits 0 even with errors in the file, so a caller can tell a crash apart.
- `review-diff.sh` prints the tier line after its base check and before the diff. When no base resolves, the first line stays `BASE UNRESOLVED:`, because the reviewer agent keys on it. If the guard call fails, the line is `tier: not computed (guard failed: <reason>)`, and the script still exits 0.
- The reviewer agent judges evidence only for files in the full class. A new item tells it to check that each new `why:` fits the code that the entry covers. Code with a calculation, a branch or a privacy rule does not belong in a slim path.
- The guard does not require evidence for full paths. That rule stays `Enforced by: review`, as in v0.8.0.

### Alternatives not taken
- A guard that requires evidence for full paths. Git ignores `.review/`, so CI has no evidence file to check (0019-2).
- The list of changed files of the evidence check (`_changed`). When no evidence block has a checked id, it returns nothing. So the tier reads zero on most changes.
- `git ls-tree` for the matches at the fork point. It refuses `:(glob)` magic.
- A new command for the tier. The tier rides on the guard and on the review input, so there is nothing new to remember.

### Evidence that changes it
- A reviewer that cannot tell slim from full in practice. Then the tier line names the files, not only the counts.
- A review that is too slow. Each `review-diff.sh` run now starts the guard through uv. The `review-diff.sh` tests took about 51 s for 17 tests after Task 2 (ledger).
## 0020-4: entries come in through the plan, and the examples live in the owned doctrine
### Choice
- No setup and no new command. At new, the skill offers the pack examples after the render and writes the paths that the user approves. At adopt, the skill proposes entries from the existing folders in step 3 and writes the approved ones in step 7. The adopt dry run cannot show these entries, and the skill says so.
- A plan that adds a new kind of low-risk code proposes a slim entry with its reason. The human approves the entry with the plan. `docs/scaffold/testing.md` and the managed `CLAUDE.md` block say this.
- The pack examples live in the owned pack doctrine of `docs/scaffold/testing.md`, not in the seed. Python: code that computes nothing, for example a charts folder. dbt: the `analyses/**` folder of each dbt project. A dbt model computes figures, so it keeps the full rules.
- The new-project skill asks after the render. The examples exist only in the rendered `docs/scaffold/testing.md` (plan review, 2026-12-11).
- The texts that asked evidence for every test now name the exception: the managed PR template checkbox and the rubric seed. The managed block reaches existing projects with the update. The seed reaches only new projects.

### Alternatives not taken
- The examples in the seed. A seed freezes at its first render, so a pack added later shows no examples.
- The question in the first interview of new-project, as the design first said. The examples are not rendered at that point.

### Evidence that changes it
- A project without a pack gets no example (a parked minor finding of the group review). If such teams add no entries, `docs/scaffold/testing.md` gets an example for every project, such as `docs/**`.
