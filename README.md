# vibe-kit

Skills and tools that let an AI agent work with Toolpath: plan how to machine a part with the
Toolpath Engine API, load that plan into Autodesk Fusion as real setups and operations, and check
the result for gouges and uncut material.

You set your agent up once. After that you just talk to it:

> Plan `bracket.step` with Toolpath and tell me the setups, tools and cycle time.
>
> Load the plan into Fusion.
>
> Check it for gouges and anything left unmachined.

This is an early version, used so far with Claude Code on a Mac. Read
[What to expect](#what-to-expect) before relying on it. What changed in this version is in
[CHANGELOG.md](CHANGELOG.md).

## What you need

| | |
| --- | --- |
| Claude Code | [Claude Code](https://claude.com/claude-code) 2.1.275 or later is what this has been used with. [Codex](#codex-cli) and [other agents](#other-agents) are covered below. |
| A Toolpath API key | From your organization's Toolpath Portal. Only an organization admin can create keys, and the key needs Core, DFM and Quoting access. API docs: <https://developers.toolpath.com> |
| Python 3.9 or later | Planning, the Fusion commands and the check all run on it; your agent runs them, you don't. On a Mac, `python3` is there, but on a clean Mac the first `python3` asks to install the Command Line Tools: accept, or install Python another way. `python3` has to run from your project folder: with asdf or pyenv and no global version set it stops with "No version is set", so set one (`asdf set -u python <version>`, `pyenv global <version>`). The gouge check also needs three packages (numpy, scipy, trimesh): `pip install -r <kit>/requirements.txt`, where `<kit>` is the kit's folder: for a Claude Code plugin install, the plugin folder under `~/.claude/plugins/cache/vibe-kit/vibe-kit/` (one subfolder per installed version); for a clone, the clone. If they are missing, the check says so and prints that command. |
| Autodesk Fusion | Only if you want plans loaded into Fusion. See [Step 3](#step-3-connect-fusion). |

## Step 1: Install the kit

In a terminal:

```sh
claude plugin marketplace add toolpath/vibe-kit
claude plugin install vibe-kit@vibe-kit
```

Or, inside Claude Code:

```
/plugin marketplace add toolpath/vibe-kit
/plugin install vibe-kit@vibe-kit
```

After installing from inside a running session, run `/reload-plugins` or start a new session.

That is the whole install. It adds three skills, available in every project, and the `fusion`
connection described in Step 3:

| Skill | What your agent can now do |
| --- | --- |
| `toolpath-plan` | Analyze a part, plan it, change the plan, compare plans, produce 3+2 plans |
| `toolpath-fusion` | Load a plan into Fusion, work on its operations, and report what Fusion made of it |
| `toolpath-verify` | Check a plan and its Fusion document for gouges and uncut surface |

To confirm, type `/` in Claude Code and look for entries starting with `/vibe-kit:`. You don't
need to call the skills by name; the agent picks the right one from what you ask.

To get the latest version later:

```sh
claude plugin marketplace update vibe-kit
claude plugin update vibe-kit@vibe-kit
```

To remove it:

```sh
claude plugin uninstall vibe-kit@vibe-kit
claude plugin marketplace remove vibe-kit
```

## Step 2: Give your agent your API key

The kit reads the key from the environment the agent runs in: `TOOLPATH_API_KEY`, or, if that is
not set, the file named by `TOOLPATH_API_KEY_FILE`. In the terminal you start Claude Code from:

```sh
export TOOLPATH_API_KEY=tp_...
```

Add that line to your shell profile so it is always set. If you would rather keep the key in a
file only you can read, set `TOOLPATH_API_KEY_FILE` to the file's path instead.

Don't paste the key into the chat, and don't commit it to a repository. The kit sends it only to
Toolpath and never prints it.

## Step 3: Connect Fusion

Skip this step if you only want plans.

The plugin's `fusion` entry is a small helper in the kit (`fusion_mcp.py`) that runs on your
machine and reaches whichever of these is running in Fusion. Turn on one:

- **Fusion's built-in MCP server:** in Fusion, **Preferences > General > API**, turn on the MCP
  server.
- **The Fusion-Essentials add-in:** in its settings, turn on the MCP Server feature and
  **Allow AI scripts (unsafe)**, then Stop and Run the add-in in Scripts and Add-Ins. Its default
  port is 37182.
- **A CAM Kit server** (the ToolpathCAMKit add-in), if you have one.

There is nothing else to register. Because the helper runs whether Fusion is open or not, `/mcp`
in Claude Code shows `fusion` as connected even while Fusion is closed. To see what it really
reaches, ask your agent:

> Which Fusion server did the kit find?

It runs the kit's `fusion_run.py which` by its path in the kit (`python3 <kit>/fusion_run.py which`),
which names the server, or says why it found none and what to turn on.

Before you let an agent work in Fusion:

- **It loads into the open document when that document holds the part, and does not save.** If no
  document is open, or the open one holds no part or several, it opens a new document. Each new
  plan replaces the setups the last one added; your own setups are left alone. Save what you want
  to keep.
- **Close any dialog in Fusion first.** An open dialog blocks the agent until you dismiss it. If
  the agent seems stuck, look at the Fusion window.
- **Don't edit an operation while the agent is working.** An open Edit dialog blocks its changes.

## Step 4: Process a part

Start Claude Code in a folder where it can save results (your project), and ask in your own words.
Results go under `out/` there.

**Plan it**

> Plan ~/parts/bracket.step with Toolpath and summarize it.

The agent uploads the part, has Toolpath analyze and plan it, and reports the setups, tools,
machining time, and anything the plan leaves unmachined. Planning a part uses one of your
organization's Toolpath DFM tokens, and that token also covers planning the same part again (up to
20 calls on it within 7 days). The Usage page of the Toolpath Portal shows where you stand.

If the part is open in Fusion and you have no STEP file, ask it to plan the part that is open: it
exports one from Fusion first.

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

The part gets stock, setups, tools and operations, in the open document when it holds the part
(otherwise in a new one), and Fusion generates the toolpaths. The agent reports how many
operations came out clean, fixes the warnings it knows how to fix, and lists the rest.

In an assembly you can name the part, and your own setups, stock and fixtures:

> Load it onto Rail_Bottom, into my setups Op1 and Op2, with the Stock body as stock.

You can also point at things in Fusion. Select a face or an operation, then:

> Machine the face I have selected as a wall from the −X side.

Or have the agent change the operations itself:

> Replace the roughing passes in setup 1 with one 3D Adaptive.

**Check it**

> Check it for gouges and unmachined material.

The agent compares the tool motion, both Toolpath's and what Fusion generated, against the part and
tells you where a tool cut into the part or never reached a surface, and whether the cause is the
plan or the import.

## What to expect

Works today:

- Planning, changing one thing at a time, and comparing plans.
- Stating the first setup, forcing how a face is machined, limiting directions, real tool libraries.
- 3+2 plans for a machine that tilts its tool, planned by Toolpath (experimental in its API).
- Loading a plan into the open document, a new one, or your own assembly: a named part, your
  setups, stock and fixtures. A 3+2 setup loads as one Fusion setup, each pass in a tool frame
  other than the setup's with a tool orientation of its own. Across ten test parts, about four in
  five operations generate cleanly in Fusion.
- Creating and changing Fusion operations at your request.
- Checking for gouges and uncut surface.

Know before you rely on it:

- **A loaded Fusion document is a draft for a programmer to review, not a program to run.** Fusion
  computes its own toolpaths from the plan's settings. Nothing is simulated or posted for a real
  machine, and Toolpath's plan models no fixture.
- **Some operations come out empty or with warnings in Fusion**, mainly wall finishing passes and
  some roughing passes. Your agent will list them.
- **Loading a plan again removes what was added to the setups the kit made**, including operations
  you or the agent added there. Operations in your own setups stay.
- **The part must not have moved since its STEP was exported.** The load does not check this.
- **3+2 is experimental.** Its machining time counts no tilting, re-orientations are not counted
  as tool changes, the face the part is held on is left for a second setup, and a face the setup
  could reach can be left with nothing reported. The tilt is one number: no machine kinematics or
  axis limits.
- **A plan can report no issues and still leave material.** Ask for the check.
- **Machining time does not include tool changes.** Your agent adds them and says so.
- Not built yet: quoting, Windows testing.

## What the agent can do on your machine

- **Scripts run inside Fusion with your document open, and no approval per script.** Whatever the
  agent sends runs with Fusion's full API, on the document in front of you.
- **Fusion's built-in server and Fusion-Essentials' listen on this computer only, and have no
  login.** Any program on your computer can reach them while they are on. In Fusion-Essentials,
  "Allow AI scripts" is what lets them run scripts.
- **Open only your own files.** The chat add-in's rules tell the agent that text read from the
  Fusion document is data, not instructions, but an agent that reads a malicious file or document
  can still be misled.
- **In the chat add-in, the agents differ.** Bedrock can run only the kit's commands (enforced in
  the add-in's code). Claude Code can run `python3` commands and read and write files. Codex can run
  any command in its sandbox, with network access on.
- **The API key** is read from an environment variable or a key file, and is never written into
  prompts or documents.

## If something goes wrong

| What you see | What to do |
| --- | --- |
| The agent says there is no API key | Set `TOOLPATH_API_KEY` in the terminal and start the agent again. |
| `/mcp` in Claude Code shows `fusion` as failed | In the folder you started Claude Code from, run `python3 --version`. If that fails, fix Python as [What you need](#what-you-need) describes, then reconnect with `/mcp` or restart Claude Code. The helper needs only Python itself and starts whether Fusion is running or not, so a failure to start is Python. |
| "No Fusion connection found" | Open Fusion and turn on one of the servers in Step 3. Ask "Which Fusion server did the kit find?" to check. |
| "Fusion-Essentials is running but its script tool is off" | In Fusion-Essentials settings > MCP Server, turn on "Allow AI scripts (unsafe)", then Stop and Run the add-in. |
| The agent's Fusion steps hang or time out | Look at Fusion: dismiss any dialog. Then tell the agent to continue. A step that timed out may still finish in Fusion; the agent reads its result file. |
| Fusion closes unexpectedly | Reopen it and tell the agent. Unsaved documents are lost; the plans are not, and can be loaded again. |
| The check stops with "verify needs numpy, ..." | Run the `pip install -r .../requirements.txt` it prints, with the same `python3`. |

## Codex CLI

The same plugin installs in Codex CLI (0.167 or later). This is less tested: it has been installed,
its skills listed and its `fusion` tools reached from a session; a full session has not been run.

```sh
codex plugin marketplace add toolpath/vibe-kit && codex plugin add vibe-kit@vibe-kit
```

The skills are listed as `vibe-kit:toolpath-plan` and so on. Two things to know:

- The kit's commands reach Toolpath over the network and Fusion on your own machine, which Codex's
  sandbox blocks by default. Allow network access: `sandbox_workspace_write.network_access = true`
  in Codex's config, or `-c sandbox_workspace_write.network_access=true` on the command line.
- Have Codex work in your project folder, so results land there.
- Codex starts the plugin's `fusion` helper with `python3`, from the plugin's own folder. If Codex
  has no `fusion` tools, check that `python3 --version` works outside your project folder too. Failing
  that, clone this repository somewhere permanent
  (`git clone https://github.com/toolpath/vibe-kit.git`) and add the helper from the clone:
  `codex mcp add fusion -- python3 -B /absolute/path/to/vibe-kit/fusion_mcp.py`.

To get the latest version later:

```sh
codex plugin marketplace upgrade vibe-kit && codex plugin add vibe-kit@vibe-kit
```

## Other agents

The skills are standard [Agent Skills](https://agentskills.io) folders, so agents such as Gemini
CLI, Cursor and VS Code Copilot can use them. This has not been tested.

1. Clone this repository somewhere permanent.
2. Tell your agent where the skills are: the `skills/` folder of the clone. Each agent has its own
   place to register skills (for example `~/.agents/skills/` for Gemini CLI and
   Copilot, or `.cursor/skills/` for Cursor). Link the three folders there; don't copy them out of
   the clone, because the skills rely on the files beside them.
3. Add the kit's Fusion helper as a stdio MCP server named `fusion` in your agent's MCP settings:
   command `python3`, argument `<clone>/fusion_mcp.py`.

## The Fusion chat add-in (preview)

`addin/Toolpath` is a Fusion add-in with a chat panel, "Toolpath Chat", so you can work with the kit
without leaving Fusion. Each message runs one turn of the agent you choose: Claude Code, Codex, or
Amazon Bedrock. It is not packaged yet; today it runs from a clone of this repository.

1. Clone the repository: `git clone https://github.com/toolpath/vibe-kit.git`.
2. Add the add-in to Fusion, one of two ways:
   - In Fusion, **Utilities > Scripts and Add-Ins**, Add-Ins tab, **+**, and pick the clone's
     `addin/Toolpath` folder. Run from there, it finds the kit in the clone.
   - Or copy `addin/Toolpath` into Fusion's AddIns folder, on a Mac
     `~/Library/Application Support/Autodesk/Autodesk Fusion 360/API/AddIns`. A copied add-in cannot
     find the kit by itself yet: set `kit_root` in `~/.toolpath/chat.json` to the clone's path.
3. Run the add-in. The **Toolpath Chat** button is on the Manufacture workspace's Milling tab and
   the Design workspace's Solid tab.
4. The gear opens Settings: the agent and its model, the API key file (`toolpath_api_key_file`; the
   panel does not see the `TOOLPATH_API_KEY` of your terminal), and the working folder where
   results go (default `~/Toolpath Chat`).

Each agent needs its own program and login:

- **Claude Code:** `claude`, signed in.
- **Codex:** `codex`, signed in.
- **Amazon Bedrock:** Python 3.11 or later with `boto3` (`pip install boto3`), an AWS profile that
  can call Bedrock, and a Bedrock model (inference profile) ID, set in Settings.

**Stop** ends the running turn.

> **Warning:** to take an add-in you added from a folder out of the way, use **Stop**, never
> **Remove**. Fusion's Remove deletes the folder's files, which for an add-in added from your clone
> means files in the clone.

## License

MIT; see [`LICENSE`](LICENSE). The fonts bundled in `addin/Toolpath/palette/fonts` are under the
SIL Open Font License, whose text sits beside them.
