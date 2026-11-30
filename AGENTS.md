# Agent workflow

- Delegate implementation through `oil-delegate` using DeepSeek Harness (`dsh`). Use `deepseek-flash` for routine work and `deepseek-v4-pro` for complex implementations or work requiring higher code quality. Codex reviews and verifies the result. Send fixes back to the implementing agent and review the updated diff.
- Start review with `git diff` for known changes. Check staged changes and include relevant untracked files when present.
- Run the tests relevant to the change before accepting it. Report review findings and any verification gaps.

<!-- CODEGRAPH_START -->
## CodeGraph

- If `.codegraph/` exists, use `codegraph_explore` before searching or reading source to locate code, trace cross-file calls, or assess impact. Load the deferred tool by name if needed. Use `codegraph explore` if the MCP tool is unavailable.
- Query by specific changed symbols or filenames to keep the output focused.
- If `.codegraph/` is absent, use the Git diff and local source to review. Initialize an index only when the user requests it.
<!-- CODEGRAPH_END -->
