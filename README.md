# vibe-kit

Skills that teach your AI agent to work with Toolpath: plan how to machine a part, load that plan
into Autodesk Fusion as real setups and operations, and check the result for gouges and uncut
material.

You set your agent up once. After that you just talk to it:

> Plan `bracket.step` with Toolpath and tell me the setups, tools and cycle time.
>
> Load the plan into Fusion.
>
> Check it for gouges and anything left unmachined.

This is an early draft, used so far with Claude Code on a Mac. Read
[What to expect](#what-to-expect) before relying on it.

## What you need

| | |
| --- | --- |
| An AI agent that supports skills | [Claude Code](https://claude.com/claude-code) 2.1.275 or later is what this has been used with. [Other agents](#other-agents) are covered below. |
| A Toolpath API key | From your organization's Toolpath Portal. Only an organization admin can create keys, and the key needs Core and Quoting access. API docs: <https://developers.toolpath.com> |
| Autodesk Fusion | Only if you want plans loaded into Fusion. It needs a server that runs scripts: the built-in MCP server (Preferences > General > API), or the Fusion-Essentials or Toolpath add-in. |
| Python on your machine | The skills use it behind the scenes; you never run it yourself. macOS already has it. |
| Access to this repository | It is private, so your `git` must be able to reach it: run `gh auth login`, then `gh auth setup-git`. |

## Step 1: Give your agent the skills

### Claude Code

In a terminal:

```sh
claude plugin install vibe-kit --marketplace toolpath/vibe-kit
```

Or, inside Claude Code:

```
/plugin marketplace add toolpath/vibe-kit
/plugin install vibe-kit@vibe-kit
```

That is the whole install. It adds four skills, available in every project:

| Skill | What your agent can now do |
| --- | --- |
| `toolpath-plan` | Analyze a part, plan it, change the plan, compare plans, produce 3+2 plans |
| `toolpath-fusion` | Load a plan into Fusion and report what Fusion made of it |
| `toolpath-feature-planning` | Feature planning: show Toolpath's regions and features on the part in Fusion, point at one, and say how to machine it |
| `toolpath-verify` | Check a plan and its Fusion document for gouges and uncut surface |

To confirm, type `/` in Claude Code and look for entries starting with `/vibe-kit:`. You don't
need to call the skills by name; the agent picks the right one from what you ask.

To get the latest version later:

```sh
claude plugin update vibe-kit@vibe-kit
```

### Codex CLI

In a terminal (Codex CLI 0.167 or later):

```sh
codex plugin marketplace add toolpath/vibe-kit && codex plugin add vibe-kit@vibe-kit
```

That installs the same four skills, listed as `vibe-kit:toolpath-plan` and so on, and registers
Fusion's MCP server under the name `fusion`. The install has been checked; a full planning session
in Codex has not been yet. Two things to know:

- The kit's commands talk to Toolpath over the network and to Fusion on your own machine. If Codex's
  sandbox blocks either, allow network access for the session.
- Have Codex work in your project folder, so results land there.

To get the latest version later:

```sh
codex plugin marketplace upgrade vibe-kit && codex plugin add vibe-kit@vibe-kit
```

### Other agents

The skills are standard [Agent Skills](https://agentskills.io) folders, so agents such as Gemini
CLI, Cursor and VS Code Copilot can use them. This has not been tested yet.

1. Clone this repository somewhere permanent.
2. Tell your agent where the skills are: the `skills/` folder of the clone. Each agent has its own
   place to register skills (for example `~/.agents/skills/` for Gemini CLI and
   Copilot, or `.cursor/skills/` for Cursor). Link the four folders there; don't copy them out of
   the clone, because the skills rely on the files beside them.
3. Add Fusion's MCP server in your agent's MCP settings, as in Step 3.

## Step 2: Give your agent your API key

Your agent reads the key from the environment it runs in. In the terminal you start it from:

```sh
export TOOLPATH_API_KEY=tp_...
```

Add that line to your shell profile so it is always set. If you would rather keep the key in a
file only you can read, set `TOOLPATH_API_KEY_FILE` to the file's path.

Don't paste the key into the chat, and don't commit it to a repository. The skills never print it.

## Step 3: Connect your agent to Fusion

Skip this step if you only want plans.

1. Open Fusion.
2. Go to **Preferences > General > API** and turn on the MCP server. Fusion now listens at
   `http://127.0.0.1:27182/mcp`. It is reachable only from your own machine, and only while Fusion
   is open.
3. Connect your agent.
   - **Claude Code:** installing the plugin already registered the server under the name `fusion`.
     Run `/mcp` and check that `fusion` shows as connected. If Fusion was closed when you started
     Claude Code, open Fusion and reconnect from that screen. To register it by hand:

     ```sh
     claude mcp add --transport http fusion http://127.0.0.1:27182/mcp --scope user
     ```
   - **Other agents:** add an HTTP MCP server with that address in the agent's MCP settings.

The Fusion-Essentials add-in (with "Allow AI scripts" on in its MCP Server settings) and the
Toolpath add-in work too, in place of the built-in server; the kit finds whichever is running. To
see what it found, run this in the kit's folder:

```sh
python3 fusion_run.py which
```

Before you let an agent work in Fusion:

- **It adds setups to the open document, or creates a new one, and does not save.** Each new plan
  replaces the setups the last one added; your own setups are left alone. Save what you want to keep.
- **Close any dialog in Fusion first.** An open dialog blocks the agent until you dismiss it. If
  the agent seems stuck, look at the Fusion window.
- **Don't edit an operation while the agent is working.** An open Edit dialog blocks its changes.

## Step 4: Process a part

Start your agent in a folder where it can save results, and ask in your own words.

**Plan it**

> Plan ~/parts/bracket.step with Toolpath and summarize it.

The agent uploads the part, has Toolpath analyze and plan it, and reports the setups, tools,
machining time, and anything the plan leaves unmachined. Each plan is a billed API call.

**Change it**

Each change makes a new plan, and the agent tells you what moved.

> Use a 12,000 rpm machine with 6 second tool changes.
>
> Make the first setup from the top and let Toolpath work out the rest.
>
> Use the tools in my Kennametal library in Fusion.
>
> Machine it in a single 3+2 setup, held from the bottom.

**Load it into Fusion**

> Load that plan into Fusion.

You get a new Fusion document with the part, stock, setups, tools and operations, and Fusion
starts generating toolpaths. The agent reports how many operations came out clean and which have
warnings.

You can also point at things in Fusion. Select a face or an operation, then:

> Machine the face I have selected as a wall from the −X side.

**Check it**

> Check it for gouges and unmachined material.

The agent compares the tool motion, both Toolpath's and what Fusion generated, against the part and
tells you where a tool cut into the part or never reached a surface, and whether the cause is the
plan or the import. The first time, it will ask to install three Python packages it needs for this.

## What to expect

Works today:

- Planning, changing one thing at a time, and comparing plans.
- Stating the first setup, forcing how a face is machined, limiting directions, real tool libraries.
- Loading a plan into a new Fusion document. Across ten test parts, about four in five operations
  generate cleanly in Fusion.
- Checking for gouges and uncut surface.

Know before you rely on it:

- **A loaded Fusion document is a draft for a programmer to review, not a program to run.** Fusion
  computes its own toolpaths from the plan's settings. Nothing is simulated or posted for a real
  machine, and no fixture is modelled.
- **Some operations come out empty or with warnings in Fusion**, mainly wall finishing passes and
  some roughing passes. Your agent will list them.
- **3+2 is approximate on the planning side.** Toolpath plans each direction as its own setup with
  no shared fixture. In Fusion the tilts can be loaded as one setup with a tool orientation each;
  ask for that when you want it.
- **Two requests are less polished than the rest:** acting on what you have selected in Fusion, and
  planning with a tool library from Fusion. Both work, but the agent has to do more of the work
  itself, so check its result.
- **A plan can report no issues and still leave material.** Ask for the check.
- **Machining time does not include tool changes.** Your agent adds them and says so.
- Not built yet: quoting, loading into your existing Fusion setups, Windows testing.

## If something goes wrong

| What you see | What to do |
| --- | --- |
| The agent says there is no API key | Set `TOOLPATH_API_KEY` in the terminal and start the agent again. |
| The install cannot reach the repository | Run `gh auth login`, then `gh auth setup-git`, and try again. |
| `fusion` is not connected | Open Fusion, check the MCP server is on in Preferences, then reconnect from `/mcp`. |
| "Tool not found: fusion_mcp_execute" | Fusion-Essentials is answering in place of the built-in server. The kit now handles it; update the kit. If it says the script tool is off, turn on "Allow AI scripts" in Fusion-Essentials settings > MCP Server and reload the add-in. |
| The agent's Fusion steps hang or time out | Look at Fusion: dismiss any dialog. Then tell the agent to continue. |
| Fusion closes unexpectedly | Reopen it and tell the agent. Unsaved documents are lost; the plans are not, and can be loaded again. |

## Working on the kit itself

See [`docs/development.md`](docs/development.md).
