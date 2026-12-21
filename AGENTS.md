# Working with Agent Toolkit

- Keep each skill portable. Put reusable instructions in SKILL.md and optional detail in references. Keep machine-specific configuration, transcripts, credentials and customer material outside this repository.
- For implementation use the built-in worker and explorer. Delegate independent design questions to architect and acceptance checks to tester when useful. Keep write ownership disjoint.
- For an independent review, use skills/independent-review/SKILL.md. Assign reviewer to the full change and add db_reviewer or security_reviewer only for a separate material risk. Reviewers do not delegate recursively.
- For commits follow skills/commit/SKILL.md. For requested pull requests follow skills/pr/SKILL.md. Verify the actual target repository and reviewed change. Keep external publication within the requested scope.
- Run python3 scripts/validate.py and python3 -m unittest discover -s tests. Before publishing inspect the exact diff for private material and third-party content. Never import a whole user configuration directory.
