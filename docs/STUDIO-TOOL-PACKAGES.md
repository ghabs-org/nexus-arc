# Tool packages

A tool package connection runs console tools in Studio's worker sandbox. The tools
are packaged as executables that describe themselves with `--schema` and run from a
`runner_args.json` file. Tools built with a compatible tool SDK work unchanged.

## Package layout

A package is a directory on the Studio host:

```
my-tools/
  manifest.yaml
  python/
    bin/my-tool        # the executable
    my_tools/...       # the tool code
    ...                # its dependencies, installed with pip install --target python/
```

`manifest.yaml` names the executables, in one of two ways:

- one top-level `executable: python/bin/my-tool`, or
- one `executable` per entry under `tools:`.

Executables must be files inside the package. Symbolic links are refused.

The worker image needs a Python version compatible with the installed
dependencies. Packages with compiled dependencies must be installed for the
worker's platform.

## Setting up a connection

1. **Create the connection.** Add a **Tool package** connection with:
   - the package directory;
   - a worker profile name from the private runtime settings.

   Save it disabled.
2. **Discover tools.** Open the connection again and choose **Discover tools**.
   - Studio runs each executable with `--schema` in the sandbox. Settings are
     passed in; secrets are not.
   - Studio stores a review of the declared tools under the package's content
     digest.
3. **Choose tools.**
   - Choose the **Enabled tools**.
   - Optionally choose tools that can **Run without approval**. Only tools that
     declare `effect: read_only` are offered there. Declare it only for a tool
     that meets all three of these:
     - it changes nothing outside the run: no messages, records, files or
       settings elsewhere;
     - it contacts no address taken from its input;
     - it writes no file or artifact whose name comes from the caller or the tool.

     The same test applies when you choose **read-only tools** on an MCP
     connection. Studio cannot check the tool's code; the declaration is the
     package author's promise, and choosing it is yours.
4. **Fill in settings.**
   - Put non-secret values in **Settings**.
   - Map each secret setting to an environment variable name in **Secret
     settings**.

   Studio refuses to enable the connection while a required setting is missing.
5. **Enable it.**

Studio refuses to enable the connection, or to call any tool, if the package on
disk no longer matches the reviewed digest. After changing a package, discover its
tools again.

## Calling tools

| Action | Who can use it | What it does |
| --- | --- | --- |
| `list_operations` | anyone with the connection | Lists the enabled tools and whether each needs approval |
| `read` | agents and workflows | Runs a tool chosen to run without approval |
| `invoke` | approved workflow steps, or a confirmed manual test | Runs any enabled tool |
| `discover` | the connection owner | Runs discovery again |

A tool that does not declare an effect is treated as one that may change things.

Every call runs in a fresh, networkless container:
- the package is mounted read-only;
- the call gets its own scratch directory.

Studio writes `runner_args.json` with:
- the arguments and the tool name;
- the settings, with secrets read from the environment at call time;
- input artifact paths;
- an output directory, a result file and a status pipe;
- a model callback socket (`ipc_socket`).

### Model calls from a tool

A tool can ask a model through the callback socket with JSON-RPC 2.0 `llm/call`
(`system_prompt`, `user_prompt`; `temperature` is accepted and ignored). Studio
answers with `{"text": ...}`.

- **Which model:** the provider and model of the run step that called the tool.
  Outside a run, or before any step chose a model, the call is refused with a
  reason the tool receives.
- **Accounting:** each call shows on the run as an invocation by `tool:<name>`
  and counts toward the monthly spending limits. A reached limit refuses it.
- **Isolation:** the model runs in an empty working directory; no project files
  reach it. The container stays without network: requests and answers pass
  through Studio.
- **Limits:**
  - up to 10 model calls per tool call;
  - prompts up to 256 KiB, answers up to 512 KiB;
  - model time counts toward the tool's time limit (the worker profile's
    `timeout`).
- **Other methods** get JSON-RPC error `-32601`.

### Volumes

Volume parameters get an empty scratch directory for the one call. Nothing in it
is kept afterwards; write files to keep to the output directory.

### Artifacts

- **Inputs:** artifact parameters take Studio artifact IDs, at most five per call.
  Studio copies the files in and passes their filenames to the tool.
- **Outputs:** files the tool writes to its output directory become Studio
  artifacts, at most 8 files and 16 MiB in all. They are attached to the current
  run.

### Results and errors

- **Result:** a successful call returns the tool's status, message, data and saved
  artifacts.
- **Errors:** a tool error, or a result with status `error`, fails the call.
  Studio reports call failures with a generic message, because tool errors can
  echo settings. Discovery failures show their reason.
- **Status messages:** lines a tool sends to its status pipe show as progress on
  the run, at most 100 per call.
