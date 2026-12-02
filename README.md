# vibe-kit: the Toolpath CAM Kit

Skills and a small command, `camkit`, that let your AI agent work with the part open in Autodesk
Fusion: plan how to machine it with Toolpath, put that plan into Fusion as real setups and
operations, and check the result for gouges and uncut material.

You set it up once. After that you just talk to your agent:

> Plan the part I have open in Fusion and tell me the setups, tools and cycle time.
>
> Put the plan into Fusion.
>
> Check it for gouges and anything left unmachined.

This is an early version, used so far with Claude Code and Codex on a Mac. Read
[What to expect](#what-to-expect) before relying on it.

## What you need

| | |
| --- | --- |
| An AI agent that supports skills | [Claude Code](https://claude.com/claude-code) or Codex, on the same computer as Fusion. [Other agents](#other-agents) are covered below. |
| Autodesk Fusion | Desktop Fusion with the Manufacture workspace (milling). No Fusion preference or MCP server needs turning on. Start it once before you install, so it creates its add-ins folder. |
| A Toolpath API key | Only for planning. From your organization's Toolpath Portal; only an organization admin can create keys. API docs: <https://developers.toolpath.com> |
| A Mac with Apple Silicon | Windows x64 is written but has not been run yet. |
| The internet, once | The first use downloads the kit's own Python and packages. After that the kit needs the internet only to reach Toolpath. |

There is nothing else to install: no Python, uv or Git. The kit brings its own.

## Step 1: Install the kit

There are two ways. Either one sets up everything: the `camkit` command, the Fusion add-in and the
skills. You don't need both.

There is no published release yet and the repository is private, so today both start from a tree
you build yourself: see [Before the first release](#before-the-first-release).

### Install with Claude Code

```sh
claude plugin install vibe-kit --marketplace toolpath/vibe-kit
```

This needs Claude Code 2.1.292 or later. While the repository is private, Claude Code fetches it
with the Git credentials already on your computer. (Both are from Claude Code's documentation and
not tested here.)

The plugin gives Claude Code the four skills and a `camkit` command. The first `camkit` command the
agent runs sets the kit up:

1. Claude Code asks you to approve the command.
2. It downloads the kit's own Python and packages, once. This takes about a minute.
3. It installs the Fusion add-in into Fusion's add-ins folder and the skills for Codex
   (`~/.agents/skills`), then runs the command the agent asked for.
4. Fusion loads the add-in the next time it starts: quit and reopen Fusion.

If Fusion has never been started, setup finishes without the add-in. Start Fusion once, then run
`camkit repair`.

### Install from Fusion

1. Download the release ZIP, `vibe-kit-<version>.zip`, and unzip it.
2. In Fusion: **Utilities > Scripts and Add-Ins > Add from device**, choose the `ToolpathCAMKit`
   folder inside the unzipped `vibe-kit` folder, then **Run**. Tick **Run on Startup** so it starts
   with Fusion. Leave the folder where it is: Fusion runs the add-in from it.
3. Fusion asks **Set up Toolpath CAM Kit?** and lists the folders setup will write. Answer **Yes**.
   Setup downloads the kit's own Python and packages once, shows its progress and ends with a
   message. If you answer **No**, the add-in asks again the next time Fusion starts, or when you
   choose **Run setup again**.

Setup installs the `camkit` command and the skills for Claude Code (`~/.claude/skills`) and Codex
(`~/.agents/skills`). The add-in adds a **Toolpath CAM Kit** panel to the toolbar (Design and
Manufacture workspaces) with **Status**, **Set API key** and **Run setup again**.

### The skills

Either way your agent gets four skills:

| Skill | What your agent can now do |
| --- | --- |
| `toolpath-cam-plan` | Analyze the open part, plan it, change one thing at a time, compare plans, plan 3+2 |
| `toolpath-cam-apply` | Put a plan into Fusion as setups and operations, generate them and report what Fusion made |
| `toolpath-cam-verify` | Check the plan's and Fusion's tool motion against the part |
| `toolpath-fusion-python` | Fusion CAM work the other skills do not cover, through its Python API, with checks first |

You don't need to call a skill by name; the agent picks the right one from what you ask.

With the plugin, `camkit` is on the agent's PATH while the plugin is enabled. In your own terminal
it is not, so give its full path:
`"$HOME/Library/Application Support/Toolpath/CAMKit/bin/camkit"`. Below it is written `camkit`;
in your own terminal, type the full path.

### Both installs on one computer

One kit serves both. Claude Code gets the skills from the plugin: the next time the agent runs
`camkit` from the plugin, it removes the Claude Code skills a Fusion setup wrote earlier, unless you
edited them. If you remove the plugin, run `camkit install-skills` to get the skills back for
Claude Code. The add-in in Fusion is whichever was set up first. The plugin keeps an add-in folder
you set up from Fusion. A folder added in Fusion after the plugin is not started; it shows a notice
naming the plugin's copy.

### Other agents

Agents that read `~/.agents/skills`, as Codex does, see the skills too. This has not been tested.
The skills run everything through `camkit`, so the agent needs permission to run that command and
to reach Fusion on this computer (localhost).

## Step 2: Give the kit your API key

Do it once, after setup, in one of two places:

- In Fusion: **Toolpath CAM Kit > Set API key**.
- In your own terminal, with the full path:

  ```sh
  "$HOME/Library/Application Support/Toolpath/CAMKit/bin/camkit" auth set
  ```

It goes into the macOS Keychain (Windows Credential Manager). `auth set` needs a terminal. A
`TOOLPATH_API_KEY` environment variable overrides it and is the way to give the key to a run with no
terminal (see [Run it unattended](#run-it-unattended)). Don't paste the key into the chat: when the
key is missing, the agent asks you to set it yourself. The kit never prints it.

## Step 3: Check the connection to Fusion

```sh
camkit doctor
```

It checks the install, the add-in and your key, and spends nothing. If Fusion is not running,
`camkit fusion start` starts it and waits for the add-in. Then open a part and save it (a STEP file
opens as an unsaved design: **File > Save**, into a project; planning needs a saved design) and ask:

> What part do I have open in Fusion?

The first time, approve your agent running `camkit`. Codex's default sandbox blocks the connection
to Fusion; allow network access for the session, for example
`codex -s workspace-write -c sandbox_workspace_write.network_access=true`.

## Step 4: Process a part

Ask in your own words. The agent asks for anything it should not guess: material, stock (it reads
the part's size and shows it, you give margins and grip), workholding, the setup orientation and
which tool library to use. A part opened from a STEP file has no tools of its own, so a library is
always needed; the agent lists Fusion's libraries for you to choose from. The answers go into
`shop.toml` in the part's job folder, and the agent shows you the file.

**Plan it**

> Plan this part with Toolpath using my Kennametal library in Fusion, and summarize it.

Analyses, plans and toolpath calculations are billed. The agent tells you what a step costs, as a
count of jobs ("1 analysis, 1 plan, plus 1 more"), not a price or credits, and waits for your go.
Asking again for the same thing reuses the recorded result instead of paying twice. It may make
two plans (top only, and top first with extra setups); it shows both and asks which one you
approve. Toolpaths are calculated for that plan (another billed job); the Fusion step needs them.

**Change it**

> Use a 12,000 rpm machine.
>
> Make the first setup from the top and let Toolpath work out the rest.
>
> Machine it in a single 3+2 setup, held from the bottom.

Each change makes a new plan, and the agent tells you what moved.

**Put it into Fusion**

> Put that plan into Fusion.

The agent first shows every pass and how it will be built, then, on your go, adds setups and
operations to the open document and generates them. The tools the plan uses are copied from the
library into the document (tools already there are not changed). Running it again creates nothing
twice, and your own edits are kept. Long parts can take minutes. Where Fusion flags a known problem (a lead that collides, for example),
the agent applies the known fix once and tells you.

**Check it**

> Check it for gouges and unmachined material.

The agent compares the tool motion, Toolpath's and what Fusion generated, against the part and
tells you where a tool cut into it or never reached a surface, by face and feature.

## Run it unattended

With nobody at the keyboard (for example `claude -p "..."`) the agent cannot ask, so the prompt has
to carry the answers and the go, and the run needs access set up first:

- The key: set `TOOLPATH_API_KEY` in the environment (`auth set` needs a terminal).
- The kit: set up already, by either install. The plugin's first `camkit` call waits for your
  approval, so make it in a session you watch.
- Permissions, in Claude Code: allow the five `camkit` commands the skills use, let the agent read
  the kit's skills (recipes and references), and let it write `shop.toml` in the job folders. Both
  folders sit outside its own working folder:

  ```sh
  KIT="$HOME/Library/Application Support/Toolpath/CAMKit"
  claude -p "<prompt>" \
    --allowedTools \
      "Bash('$KIT/bin/camkit' context *)" \
      "Bash('$KIT/bin/camkit' workspace *)" \
      "Bash('$KIT/bin/camkit' run *)" \
      "Bash('$KIT/bin/camkit' doctor *)" \
      "Bash('$KIT/bin/camkit' api *)" \
      "Read(~/.claude/skills/toolpath-*/**)" \
    --add-dir "$KIT/workspaces" \
    --permission-mode acceptEdits
  ```

  These narrower rules have not been run headless yet; the earlier single rule for the whole
  launcher was. It is also unchecked whether a rule ending in ` *` matches a command run with no
  arguments (a bare `context` or `doctor`). They do not allow `uninstall`, `install-skills` or
  `auth`. `run` runs any Python it is given, from a file or typed inline, so allowing it lets the
  agent run any code as you: use an unattended run only on your own parts and prompts.

  The rules do not cover a launcher command with a `VAR=...;` prefix or a pipe (`| head`): run the
  launcher command plainly (the agent reruns it so). If a command is still denied, the agent stops
  and names it.

  These rules are for skills installed by the Fusion install, which run the launcher by its full
  path. The plugin's skills run plain `camkit` and live in the plugin's folder, so they need rules
  such as `"Bash(camkit context *)"` instead; no unattended run with the plugin has been tried.
- The prompt: material, stock margins and grip, workholding, the setup direction, the tool library,
  which plan, and what it may spend and write. A stated limit is the go for the steps inside it. For
  example:

> Plan this part with Toolpath and load it into Fusion, then check it. Aluminum, a vise, stock 2 mm
> over the part on each side and 8 mm below it, top setup facing +Z with its origin on the stock
> top, tools from the library "Kennametal". You may spend up to 1 analysis, 2 plans and 1 toolpath
> calculation. Use the plan with fewer setups. You may write the ready passes into the open
> document, no untested kinds. Don't save.

Without a stated limit the run stops at the first billed step and reports what it would cost; without
"write", it stops after the preview.

## What to expect

Works today:

- Planning, changing one input at a time, comparing a top-only plan with a multi-setup plan.
- Putting a plan into Fusion. Facing, adaptive, floor, wall and drill operations were built and
  generated on one test plate; other kinds are built only when you accept them as untested.
- 3+2: several plan setups in one Fusion setup, each tilted one with its own tool orientation.
  Each later setup continues from the stock the one before left.
- Checking motion for gouges and uncut surface.

Know before you rely on it:

- **A Fusion document from the kit is a draft for a programmer to review, not a program to run.**
  Fusion computes its own toolpaths from the plan's settings. Nothing is simulated or posted for a
  real machine, and no fixture is modelled.
- **The kit writes into the open document and never saves it.** Save what you want to keep.
- **Close any dialog in Fusion first.** An open dialog blocks the agent until you dismiss it.
- **Some operations come out empty or with warnings.** The agent lists every one. Passes with no
  Fusion operation get a note in the setup saying why.
- **3+2 is approximate on the planning side.** Toolpath plans each direction as its own setup with
  no shared fixture.
- **The automatic fixes for Fusion's warnings (short leads, scallop overlap) have only run against
  test doubles.** The agent reports every change with its old and new value.
- **A plan can report no issues and still leave material.** Ask for the check.
- **A part opened from a STEP file has not been run live end to end.** Apply makes its Manufacture
  data and adds the plan's tools there; that path is tested only against test doubles.
- **Evidence is thin.** Everything above ran on one synthetic plate on one Mac. No customer part
  has been run, and the motion check has not yet run end to end on a live document.
- **Both installs are new and only partly tried.** The in-Fusion setup dialogs have not yet run in
  a live Fusion, and neither install has been done from a real release. The Windows scripts are
  written but have never run. macOS only so far.
- Not built yet: turning, a post for your own machine (the kit posts with Fusion's generic Fanuc
  post for its checks), quoting, a signed or App Store add-in, testing on Windows.

### Before the first release

There is no published release yet and the repository is private, so `--marketplace
toolpath/vibe-kit` and the release ZIP do not work yet. Build the tree from a clean checkout of
this repository (needs Git and [uv](https://docs.astral.sh/uv/)):

```sh
uv run --locked python packaging/assemble_addin.py
uv run --locked python packaging/build_dist.py --tree --addin build/addin/ToolpathCAMKit --out dist
```

Then install from it in one of the two ways:

- Claude Code: `claude plugin install vibe-kit --marketplace "$PWD/dist/vibe-kit"`.
- Fusion: in **Add from device**, choose `dist/vibe-kit/ToolpathCAMKit`.

## Update the kit

- **Claude Code.** After Claude Code installs a newer `vibe-kit` plugin, the next `camkit` call
  sets the new version up the same way as the first. Quit and reopen Fusion afterwards.
- **Fusion.** Put the new release's `ToolpathCAMKit` folder where the old one was, then quit and
  reopen Fusion. The add-in asks **Update Toolpath CAM Kit?**; answer **Yes**.

Either way your API key and job folders are kept. Then run `camkit doctor`: the `install` and
`fusion` lines should read `ok`, with the new version. Updating has not been tried yet.

## If something goes wrong

| What you see | What to do |
| --- | --- |
| No API key (`missing_api_key`) | In Fusion, **Toolpath CAM Kit > Set API key**; or run `camkit auth set` in your terminal, or set `TOOLPATH_API_KEY`. |
| Setup failed (the Fusion message, or the first `camkit` call) | The message names the step. The details are in `runtime/bootstrap.log` in the kit folder (`~/Library/Application Support/Toolpath/CAMKit`). Check the internet connection, then choose **Run setup again** or rerun the command. |
| Fusion says the kit is already installed for Fusion at another folder | The plugin set the kit up first and its add-in is the one Fusion uses: remove the folder you added in Scripts and Add-Ins. To use your folder instead, remove the copy there, run `camkit uninstall`, then **Run setup again**. |
| The agent cannot reach Fusion (`fusion_unavailable`) | Run `camkit fusion start`, then `camkit doctor`. |
| `camkit doctor` says the add-in is not healthy | It shows the add-in's log. Run `camkit repair`, then quit and reopen Fusion. |
| The agent's Fusion steps hang (`fusion_blocked`) | Look at Fusion, dismiss any dialog, and tell the agent to continue. |
| Fusion closed unexpectedly (`fusion_crashed`) | Run `camkit fusion start`, reopen the document and tell the agent. Unsaved changes are lost; the plans are not, and can be put in again without paying again. |
| `camkit doctor` says Fusion's add-in is not installed yet | Fusion had not been started when the plugin set the kit up. Start Fusion once, then run `camkit repair`. |
| `save_required` | Save the design in Fusion first (a STEP file opens unsaved). Planning needs a saved design. |
| `choose_library` | The part has no tools of its own. Tell the agent which tool library to use. |
| `choose_plan` | More than one plan is recorded. Tell the agent which one you approve. |
| `stale_document` | You switched documents. The agent asks which one you mean. |
| `loopback_denied` in Codex | Allow network access for the session (Step 3). |

`camkit uninstall` removes the kit but keeps your jobs, Fusion documents and edited skills. Your API
key stays in the keychain unless you pass `--remove-credentials`. An add-in folder you added in
Fusion stays where it is; remove it in Scripts and Add-Ins. Remove the plugin in Claude Code.

## More

- [Overview](docs/overview.md): what works and the evidence for it, known limitations.
- [Agent guide](docs/agent-guide.md): how the agent uses the kit.
- [Architecture](docs/architecture.md), [mapping](docs/mapping.md) and
  [decisions](docs/decisions/README.md): how it is built and why.
- [Development](docs/development.md): working on the kit itself.
