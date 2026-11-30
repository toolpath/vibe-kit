# vibe-kit

Skills and tools that let an AI coding agent work with Toolpath: plan how to machine a part, load
that plan into Autodesk Fusion as real setups and operations, and check the result for gouges and
uncut material.

You talk to your agent. It does the rest:

> Plan `bracket.step` with Toolpath and tell me the setups, tools and cycle time.
>
> Face that surface in the first operation instead, and show me what changed.
>
> Load the plan into Fusion, then check it for gouges and anything left unmachined.

This is an early draft. It has been used on one Mac with Claude Code. Read
[What works and what doesn't](#what-works-and-what-doesnt) before relying on it.

## What you need

| | |
| --- | --- |
| A Toolpath API key | From your organization's Toolpath Portal. Only an organization admin can create keys. Planning needs Core and Quoting access on the key. API docs: <https://developers.toolpath.com> |
| An agent that supports skills | These instructions are for [Claude Code](https://claude.com/claude-code) 2.1.275 or later. Notes for other tools are [below](#other-agents). |
| Python 3.9 or later | Already on macOS. For the verification step, Python 3.11 or later. |
| Autodesk Fusion | Only for loading plans into Fusion. A version with the built-in MCP server (Preferences > General > API). |
| Access to this repository | It is private. Your `git` must be able to clone it: run `gh auth login` and then `gh auth setup-git`, or use an SSH key. |

## 1. Install the skills

In a terminal:

```sh
claude plugin install vibe-kit --marketplace toolpath/vibe-kit
```

Or inside Claude Code:

```
/plugin marketplace add toolpath/vibe-kit
/plugin install vibe-kit@vibe-kit
```

That downloads this repository and makes its three skills available in every project. To confirm,
type `/` in Claude Code and look for:

- `/vibe-kit:toolpath-plan`
- `/vibe-kit:toolpath-fusion`
- `/vibe-kit:toolpath-verify`

You don't have to call them by name. Asking for a machining plan, or to load one into Fusion, is
enough for the agent to pick the right one.

To update later:

```sh
claude plugin update vibe-kit@vibe-kit
```

### Or work from a clone

If you want to read or change the code:

```sh
git clone https://github.com/toolpath/vibe-kit.git
claude --plugin-dir ./vibe-kit
```

## 2. Set your API key

In the terminal you start your agent from:

```sh
export TOOLPATH_API_KEY=tp_...
```

Or keep the key in a file only you can read and point to it:

```sh
export TOOLPATH_API_KEY_FILE=~/.config/toolpath/api-key
```

Add the line to your shell profile to make it permanent. Don't paste the key into a chat or commit
it to a repository. The tools never print it.

The API address defaults to `https://api.toolpath.com`. Set `TOOLPATH_API_URL` to use another.

## 3. Set up Fusion's MCP server

Skip this if you only want plans and not Fusion.

1. Open Fusion.
2. Go to **Preferences > General > API** and turn on the MCP server. Fusion then listens at
   `http://127.0.0.1:27182/mcp`, on your machine only, and only while Fusion is open.
3. Connect your agent to it. Installing the plugin registers it for you under the name `fusion`.
   To add it by hand, or to check:

   ```sh
   claude mcp add --transport http fusion http://127.0.0.1:27182/mcp --scope user
   claude mcp list
   ```

   `--scope user` makes it available whichever folder you start Claude Code in.
4. In Claude Code, run `/mcp` and confirm `fusion` is connected. If Fusion was closed when you
   started, open it and reconnect from that screen.

Things to know before you let an agent drive Fusion:

- **It creates new documents and never saves them.** Save what you want to keep.
- **Close any dialog in Fusion first.** A dialog blocks the agent's calls until you dismiss it. If
  the agent seems stuck, look at the Fusion window.
- **Don't edit an operation while the agent is working.** An open Edit dialog blocks changes.

## 4. First run

Start Claude Code in a folder where results can be written, and ask:

> Plan ~/parts/bracket.step with Toolpath and summarize it.

The agent analyzes the part, plans it, and reports setups, tools, machining time and anything left
unmachined. Results are saved under `out/bracket/run-1/`. Every plan is a billed API call.

Then iterate. Each change is a new run, and the agent compares them:

> Use a 12,000 rpm machine with 6 second tool changes.
>
> Make the first setup from the top and let Toolpath work out the rest.
>
> Machine it in a single 3+2 setup, held from the bottom.

With Fusion open:

> Load run-2 into Fusion.

You get a new Fusion document with the part, stock, setups, tools and operations, and Fusion starts
generating toolpaths. Then:

> Check it for gouges and unmachined material.

The first time, the verification step needs three Python packages:

```sh
pip install numpy scipy trimesh
```

## Using the tools without an agent

Everything the skills do is a command you can run yourself from a clone of this repository:

```sh
python3 engine/toolpath.py analyze bracket.step      # once per part
python3 engine/toolpath.py plan bracket              # plan with engine/defaults.json
python3 engine/toolpath.py summary bracket           # setups, time, tools, what is left uncut
python3 engine/toolpath.py plan bracket --overrides change.json
python3 engine/toolpath.py diff bracket run-1 run-2  # what changed between two plans
python3 engine/toolpath.py mesh bracket              # needed once for verification
python3 -m verify.report out/bracket/run-1           # gouges and uncut surface
```

What goes in an overrides file (machine, stock, workholding, stated setups, tool libraries, 3+2) is
in [`skills/toolpath-plan/references/request-recipes.md`](skills/toolpath-plan/references/request-recipes.md)
and [`three-plus-two.md`](skills/toolpath-plan/references/three-plus-two.md).

Loading into Fusion goes through Fusion's MCP server; the steps are in
[`skills/toolpath-fusion/SKILL.md`](skills/toolpath-fusion/SKILL.md).

## What works and what doesn't

Works:

- Planning, re-planning with one thing changed, and comparing plans.
- Stating the first setup, forcing how a face is machined, limiting directions, real tool libraries.
- Loading a plan into a new Fusion document. Ten test parts load; about four in five operations
  generate cleanly in Fusion.
- Checking Toolpath's motion, and Fusion's, against the part for gouges and uncut surface.

Know before you rely on it:

- **A loaded Fusion document is a draft for a programmer to review, not a program to run.** Fusion
  computes its own toolpaths from the plan's settings. Nothing is simulated or posted for a real
  machine, and no fixture is modelled.
- **Some operations come out empty or with warnings in Fusion**, mainly wall finishing passes whose
  lead-in does not fit and roughing passes that start below the stock top. The causes are listed in
  [`skills/toolpath-fusion/references/fusion-mcp.md`](skills/toolpath-fusion/references/fusion-mcp.md).
- **3+2 is approximate.** The API plans each direction as its own setup with no shared fixture, and
  a 3+2 plan loads into Fusion as one setup per tilt.
- **A plan can report no issues and still leave material.** Use the verification step.
- **Machining time does not include tool changes**, and a machine's rpm limit is not applied to
  tools taken from a Fusion tool library.
- Not built yet: quoting, loading into your existing Fusion setups, Windows testing.

## Other agents

The skills are plain [Agent Skills](https://agentskills.io) folders under `skills/`, so other tools
can read them. This has not been tested. Clone the repository and keep the skills inside the clone,
because they call the scripts beside them. Codex CLI, Gemini CLI and VS Code Copilot look for
skills in `.agents/skills/` in a project or `~/.agents/skills/` for a user; Cursor looks in
`.cursor/skills/`. Register Fusion's MCP server at `http://127.0.0.1:27182/mcp` in that tool's own
MCP settings.

## For contributors

| Path | What |
| --- | --- |
| `skills/` | The three skills and their reference notes |
| `engine/` | Command-line runner for the Engine API (standard library only) |
| `loader.py` | The one module a script run inside Fusion imports |
| `tp_import/` | The importer: CAM export to Fusion setups, tools and operations |
| `verify/` | Gouge and uncut-surface check |
| `tests/`, `fusion_tests/` | Unit tests; tests that run inside Fusion |
| `docs/design-patterns.md` | The patterns this repository uses |

```sh
pip install -r requirements.txt
python3 -m unittest discover tests        # Python 3.11 or later
claude plugin validate .
```

`tp_import/`, `fusion_tests/`, `devtools/` and six files in `tests/` are a copy of
[toolpath/f360-experiments](https://github.com/toolpath/f360-experiments) at `main`, commit
`666be90`, plus that repository's unmerged `import-pass-failures` branch. `engine/api.py` started
from its `toolpath_api.py`. Importer changes that belong upstream should go back there as a pull
request.
