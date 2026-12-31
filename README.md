# Mercury

A desktop app I use to keep track of my projects. Every project gets a board, docs, and Claude agents that work right in the repo.

![The board, in Mercury Dark](docs/screenshots/board.png)

<p>
  <img src="docs/screenshots/agent.png" alt="An agent session mid-run, in Mercury Light" width="49%">
  <img src="docs/screenshots/docs.png" alt="A project doc, in Hot Pink" width="49%">
</p>

## What's in it

- **Projects**: point one at a local git repo. It picks up the GitHub repo from `origin`. Or make it a personal one for non-code stuff.
- **Board**: kanban for tasks, which can have subtasks (and those can too). Hand a task to an agent and it moves itself along the board as the agent works on it. Old done tasks get archived. "I have some time" picks one thing to work on when I have a bit of time.
- **Docs**: the project's memory. Agents read and write them as they go, so they don't start from zero every time. Search is local (keywords + a small embedding model). Shell commands in docs and tasks run with one click.
- **Mercury remembers**: agents remember how I like things done when I correct them, new projects ask a couple of quick questions up front, and Mercury suggests things it noticed in my sessions.
- **Agents**: Claude Code sessions through the Agent SDK. Pick how much they can do without asking, approve stuff in the transcript, send messages while they work, attach files for them to look at, use my Claude skills (type `/`). Tasks they mention are clickable, and ones they spin off can go straight to a new agent with one click. Can give them a Chrome window to browse with, too. When they're stuck they can look up what earlier sessions did. Focus mode hides everything but the conversation (good on a vertical monitor). My recent conversations stay in the sidebar so I can jump back after poking around. A session can get its own git worktree so two don't step on each other, then I merge it, open a PR or toss it. Leftover worktrees show up in Source Control.
- **✨ Organize**: lets an agent clean up the board or docs so I don't have to.
- **Source Control**: basically VS Code's git panel. It can write commit messages too, and summarize any file's change (here or in a session). Any changed file opens in VS Code in one click.
- **GitHub**: open PRs and issues, and can sync issues onto the board. Uses `gh`.
- **Scratch**: a catch-all project for sessions that don't belong anywhere. When something in there gets serious, an agent helps move it to a real project.
- Plus settings, themes, and a usage gauge so I know when I'm about to hit my limit.

## Install

Grab `Mercury-Setup-<version>.exe` from [Releases](https://github.com/jacksonstubblefield/mercury/releases) and run it. Windows only for now. Python and everything else come bundled; you just need git and a Claude login (sign in from Settings, or set `ANTHROPIC_API_KEY`). It's not code-signed yet, so SmartScreen will complain: **More info → Run anyway**.

## Running it from source

You need Python 3.10+, Node 20+, git, and either a Claude Code login or `ANTHROPIC_API_KEY`. `gh` is optional (only the GitHub tab needs it).

```bash
npm run setup   # once
npm run dev     # Vite + Electron, backend on :8765
npm start       # built version
npm test        # backend tests + typecheck
npm run release # builds dist/Mercury-Setup-<version>.exe
```

To ship a release, bump the version (`package.json`, `frontend/package.json`, `backend/pyproject.toml`, `backend/mercury/__init__.py`) and push a `v<version>` tag. CI builds the installer and drafts a GitHub release.

Data lives in `~/.mercury`.

## How it's built

- `desktop/`: Electron. Starts the backend and opens the window.
- `frontend/`: React + TypeScript + Vite.
- `backend/`: FastAPI + SQLite + `claude-agent-sdk`.

The backend only listens on `127.0.0.1` and rejects unknown origins, since it can run code on your machine.

## Config

All optional.

| Variable | Default | What it does |
|---|---|---|
| `MERCURY_DATA_DIR` | `~/.mercury` | Where the database goes |
| `MERCURY_PORT` | `8765` (dev) / random (app) | Backend port |
| `MERCURY_UI_PORT` | `5173` | Vite port in dev |
| `MERCURY_AGENT_MODEL` | `claude-opus-5-5` | Default agent model |
| `MERCURY_COMMIT_MESSAGE_MODEL` | `claude-haiku-5-5` | Writes commit messages |
| `MERCURY_CHANGE_SUMMARY_MODEL` | `claude-haiku-5-5` | Summarizes a file's change |
| `MERCURY_DOC_SUMMARY_MODEL` | `claude-haiku-5-5` | Writes doc summaries |
| `MERCURY_DOC_SUMMARIES` | `1` | `0` turns off background doc summaries |
| `MERCURY_EMBEDDINGS` | `1` | `0` for keyword-only doc search |
| `MERCURY_EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | Embedding model for doc search |
| `MERCURY_EMBEDDING_THREADS` | `4` | CPU threads for embedding |
| `MERCURY_PYTHON` | `backend/.venv` (or bundled) python | Python Electron uses for the backend |
| `MERCURY_ALLOWED_ORIGINS` | none | Extra allowed origins, comma-separated |
