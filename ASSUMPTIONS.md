# Assumptions

- Phase 0 uses the currently checked out ops API as the behavior baseline because no isolated staging stack is available yet. The local ASGI golden is valid for those routes only; production and legacy parity remain unverified.
- The three tracked `.env.staging.*` snapshots are local operational data. Removing them from Git index while retaining local files is the least destructive way to stop future tracking. Existing Git history still needs credential rotation and an owner-reviewed history cleanup if required.
- The missing sibling `Data-construction-pipeline` repository is an environmental blocker. Its test is left failing rather than silently skipped.
- Black's current default format would rewrite 39 existing files. Phase 0 records the baseline failure and defers bulk formatting to a separately reviewed change because a large formatting diff would obscure behavior comparison.
