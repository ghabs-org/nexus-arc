"""Tool packages: console-executable tools run in the pinned, networkless sandbox.

A package is a directory with a `manifest.yaml` naming its executable
(`python/bin/<script>`, dependencies under `python/`). Discovery runs
`<exe> --schema` inside the sandbox and stores the result as a review keyed by
the package's content digest. A connection can be enabled only for a reviewed
digest, and every call re-checks that the package on disk still matches it.

A tool may be marked read-only only if it declares `effect: read_only`; the
owner can always leave it approval-required. Read-only tools run through the
`read` action (agents may use it); everything else needs `invoke`, which is a
write action and so needs an approved workflow node or an explicit confirmation.
"""

import asyncio
import base64
import hashlib
import inspect
import json
import os
import re
import tempfile
from pathlib import Path

ACTIONS = ["list_operations", "discover", "read", "invoke"]
EFFECTS = {"read_only", "side_effecting"}
TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")
MAX_PACKAGE_FILES = 20000
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_STATUS_LINES = 100
MAX_CALLBACK_PROMPT = 256 * 1024
MAX_CALLBACK_TEXT = 512 * 1024

# Runs inside the container (stdlib only). The job spec arrives as the frame's
# "code"; the tool runs in isolated mode from the read-only package mount.
TOOL_WRAPPER = r"""
import base64,json,os,pathlib,queue,resource,select,socket,subprocess,sys,threading
input_deadline=threading.Timer(15,lambda:os._exit(124));input_deadline.daemon=True;input_deadline.start()
frame=sys.stdin.buffer.readline(48*1024*1024+2)
if len(frame)>48*1024*1024+1 or not frame.endswith(b'\n'):raise ValueError('Invalid worker input frame')
request=json.loads(frame)
input_deadline.cancel();input_deadline.join()
job=json.loads(request['code'])
root=pathlib.Path(job['root']);package=pathlib.Path(job['package'])
inputs=root/'inputs';outputs=root/'outputs';volumes=root/'volumes'
inputs.mkdir();outputs.mkdir();volumes.mkdir()
for item in request['files']:
    name=item['filename']
    if pathlib.Path(name).name!=name or name in {'.','..'}:raise ValueError('Invalid input filename')
    (inputs/name).write_bytes(base64.b64decode(item['content_base64'],validate=True))
executable=package/job['executable']
if not executable.is_file():raise ValueError('Package executable is missing')
boot="import runpy,sys;sys.path.insert(0,sys.argv[1]);sys.argv=sys.argv[2:];runpy.run_path(sys.argv[0],run_name='__main__')"
argv=[sys.executable,'-I','-c',boot,str(package/'python'),str(executable)]
if job['mode']=='schema':
    argv.append('--schema')
    if job.get('config'):
        (root/'config.json').write_text(json.dumps(job['config']));argv+=['--config',str(root/'config.json')]
else:
    runner=dict(job['runner_args'])
    for key,meta in runner.get('artifact_metadata',{}).items():meta['local_path']=str(inputs/meta['filename'])
    runner['artifact_paths']={k:m['local_path'] for k,m in runner.get('artifact_metadata',{}).items()}
    mounts=[]
    for index,mount in enumerate(runner.get('volume_mounts',[])):
        path=volumes/str(index);path.mkdir();mounts.append({'volume_id':str(index),'mount_path':str(path),'read_only':False})
    ipc=''
    if job.get('callbacks'):
        # The tool connects at start; llm/call requests go to the host as marked stdout lines.
        server=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);ipc=str(root/'ipc.sock');server.bind(ipc);server.listen(1)
    runner.update(volume_mounts=mounts,output_dir=str(outputs),result_file=str(root/'result.json'),status_pipe=str(root/'status'),ipc_socket=ipc)
    os.mkfifo(root/'status');(root/'runner_args.json').write_text(json.dumps(runner));argv.append(str(root/'runner_args.json'))
status=[];done=threading.Event()
# Open the reader before the tool starts, so its non-blocking writer open succeeds.
fd=os.open(root/'status',os.O_RDONLY|os.O_NONBLOCK) if (root/'status').exists() else None
def statuses():
    if fd is None:return
    buffer=b''
    while True:
        ready=select.select([fd],[],[],0.1)[0]
        chunk=os.read(fd,65536) if ready else b''
        if chunk:
            buffer+=chunk
            *lines,buffer=buffer.split(b'\n')
            for line in lines:
                if len(status)<100:
                    try:status.append(str(json.loads(line).get('status',''))[:2000])
                    except Exception:pass
        elif done.is_set():return
reader=threading.Thread(target=statuses,daemon=True);reader.start()
replies=queue.Queue()
def owner():
    # Host replies arrive on stdin; end of stdin means the owner went away. Raw reads:
    # a daemon thread blocked in the buffered reader would abort interpreter shutdown.
    buffer=b''
    while True:
        chunk=os.read(0,65536)
        if not chunk or len(buffer)>2*1024*1024:os._exit(125)
        buffer+=chunk
        while b'\n' in buffer:
            line,buffer=buffer.split(b'\n',1);replies.put(line)
def rpc(ident,**fields):return (json.dumps({'jsonrpc':'2.0','id':ident,**fields})+'\n').encode()
def answer(line):
    try:request=json.loads(line);ident=request.get('id')
    except Exception:return rpc(None,error={'code':-32700,'message':'Parse error'})
    if request.get('method')!='llm/call':return rpc(ident,error={'code':-32601,'message':'Method not found'})
    sys.stdout.buffer.write(b'\x1e'+json.dumps({'method':'llm/call','params':request.get('params')}).encode()+b'\n');sys.stdout.buffer.flush()
    reply=json.loads(replies.get())
    if 'error' in reply:return rpc(ident,error={'code':-32000,'message':str(reply['error'])})
    return rpc(ident,result=reply['result'])
def serve():
    while not done.is_set():
        if not select.select([server],[],[],0.1)[0]:continue
        connection,_=server.accept();buffer=b''
        with connection:
            while len(buffer)<=1024*1024:
                chunk=connection.recv(65536)
                if not chunk:break
                buffer+=chunk
                while b'\n' in buffer:
                    line,buffer=buffer.split(b'\n',1);connection.sendall(answer(line))
if job['mode']!='schema' and job.get('callbacks'):threading.Thread(target=serve,daemon=True).start()
def limits():
    resource.setrlimit(resource.RLIMIT_CPU,(request['timeout'],request['timeout']))
    resource.setrlimit(resource.RLIMIT_FSIZE,(16*1024*1024,16*1024*1024))
    resource.setrlimit(resource.RLIMIT_NOFILE,(request['open_files'],request['open_files']))
with (root/'stdout').open('wb') as out,(root/'stderr').open('wb') as err:
    result=subprocess.Popen(argv,cwd=root,env={'PATH':os.defpath,'HOME':str(root),'TMPDIR':str(root)},
        stdin=subprocess.DEVNULL,stdout=out,stderr=err,preexec_fn=limits)
    threading.Thread(target=owner,daemon=True).start()
    try:result.wait(timeout=request['timeout'])
    except BaseException:
        result.kill();result.wait();raise
done.set();reader.join(timeout=2)
def tail():
    with (root/'stderr').open('rb') as error:
        error.seek(max(0,(root/'stderr').stat().st_size-2000))
        return error.read(2000).decode(errors='replace')
answer=root/'result.json' if (root/'result.json').exists() else root/'stdout'
if result.returncode and (job['mode']=='schema' or answer.name=='stdout'):raise ValueError('Tool failed: '+tail())
if answer.stat().st_size>1024*1024:raise ValueError('Tool output exceeds one MiB')
files=[];total=0
for path in sorted(outputs.rglob('*')):
    if path.is_symlink():raise ValueError('Output links are not allowed')
    if not path.is_file():continue
    if path.parent!=outputs:raise ValueError('Output files must be directly inside the output directory')
    total+=path.stat().st_size
    if total>16*1024*1024 or len(files)>=8:raise ValueError('Output artifacts exceed limit')
    files.append({'filename':path.name,'content_base64':base64.b64encode(path.read_bytes()).decode()})
print(json.dumps({'stdout':answer.read_text(errors='replace'),'files':files,'status':status}))
"""


def _executables(path):
    """Executables named by manifest.yaml: one top-level `executable`, or one per tool entry."""
    import yaml

    manifest = Path(path) / "manifest.yaml"
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError("The package needs a manifest.yaml naming its executable")
    data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError("manifest.yaml must be a mapping")
    tools = data.get("tools") if isinstance(data.get("tools"), dict) else {}
    names = (
        [data["executable"]]
        if data.get("executable")
        else [
            (entry or {}).get("executable") or f"python/bin/{name}" for name, entry in tools.items()
        ]
    )
    if not names or len(names) > 100:
        raise ValueError("manifest.yaml must name between 1 and 100 executables")
    for executable in names:
        parts = Path(executable).parts if isinstance(executable, str) else ()
        if not parts or Path(executable).is_absolute() or ".." in parts:
            raise ValueError("manifest.yaml must name executables inside the package")
        target = Path(path) / executable
        if not target.is_file() or target.is_symlink():
            raise ValueError(f"{executable} is not a file in the package")
    return list(dict.fromkeys(names))


def package_digest(path):
    """SHA-256 over every file's relative path and bytes (bytecode caches skipped)."""
    root = Path(path)
    if not root.is_dir() or root.is_symlink():
        raise ValueError("Tool package path must be an existing directory")
    digest, count, size = hashlib.sha256(), 0, 0
    for folder, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            item = Path(folder) / name
            if item.is_symlink():
                raise ValueError("Packages cannot contain symbolic links")
            count, size = count + 1, size + item.stat().st_size
            if count > MAX_PACKAGE_FILES or size > MAX_PACKAGE_BYTES:
                raise ValueError("Packages are limited to 20000 files and 512 MiB")
            digest.update(item.relative_to(root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(item.read_bytes()).digest())
    return digest.hexdigest()


def validate_toolpackage(data):
    from nexus.core.studio_connections import env_name

    path = data.get("path")
    if not isinstance(path, str) or not Path(path).is_absolute() or len(path) > 1000:
        raise ValueError("Use the absolute path of the tool package directory on this host")
    profile = data.get("profile", "python")
    if not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile):
        raise ValueError("Choose a configured worker profile")
    tools, read_only = data.get("tools", []), data.get("read_only_tools", [])
    if (
        not isinstance(tools, list)
        or len(tools) > 100
        or not all(isinstance(t, str) and TOOL_NAME.fullmatch(t) for t in tools)
    ):
        raise ValueError("Choose at most 100 discovered tool names")
    if not isinstance(read_only, list) or any(t not in tools for t in read_only):
        raise ValueError("Read-only tools must be selected from the enabled tools")
    config = data.get("config", {})
    if (
        not isinstance(config, dict)
        or len(config) > 50
        or any(
            not isinstance(k, str)
            or len(k) > 128
            or not isinstance(v, (str, int, float, bool))
            or len(str(v)) > 2000
            for k, v in config.items()
        )
    ):
        raise ValueError("Tool configuration maps up to 50 names to short values")
    secrets = data.get("config_env", {})
    if not isinstance(secrets, dict) or len(secrets) > 50:
        raise ValueError("Secret configuration maps names to environment variables")
    digest = data.get("digest", "")
    if not isinstance(digest, str) or digest and not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Package digest comes from a discovery run")
    actions = data.get("actions", ACTIONS)
    if not isinstance(actions, list) or set(actions) - set(ACTIONS):
        raise ValueError("Unknown tool package action")
    if type(data.get("enabled", False)) is not bool:
        raise ValueError("Enabled must be true or false")
    return {
        "type": "toolpackage",
        "enabled": data.get("enabled", False),
        "path": path,
        "profile": profile,
        "tools": list(dict.fromkeys(tools)),
        "read_only_tools": list(dict.fromkeys(read_only)),
        "config": dict(config),
        "config_env": {str(k)[:128]: env_name(v) for k, v in secrets.items()},
        "digest": digest,
        "actions": list(dict.fromkeys(actions)),
    }


class StudioToolPackages:
    def __init__(self, studio):
        self.studio = studio

    @property
    def sandbox(self):
        return self.studio.data_tools.sandbox

    def _run(self, data, executable, job, files=(), callback=None):
        spec = {
            "root": "/work",
            "package": "/package",
            "executable": executable,
            "callbacks": callback is not None,
            **job,
        }
        return self.sandbox.execute(
            json.dumps(spec),
            list(files),
            data["profile"],
            wrapper=TOOL_WRAPPER,
            mount=(data["path"], "/package"),
            **({"callback": callback} if callback else {}),
        )

    def _model_callback(self, data, run_id, actor, tool):
        """Answer a tool's llm/call with the provider and model of the run step that called it."""

        def ask(request):
            params = request.get("params")
            if request.get("method") != "llm/call" or not isinstance(params, dict):
                raise ValueError("Tools can only ask for llm/call")
            system, user = params.get("system_prompt") or "", params.get("user_prompt")
            if (
                not isinstance(system, str)
                or not isinstance(user, str)
                or not user.strip()
                or len(system) + len(user) > MAX_CALLBACK_PROMPT
            ):
                raise ValueError(
                    "llm/call takes a user prompt and an optional system prompt, 256 KiB in all"
                )
            run = self.studio.run(run_id) if run_id else {}
            provider = run.get("provider")
            if not provider or provider == "auto":
                raise PermissionError("Model calls from a tool need a run step that chose a model")
            prompt = f"{system}\n\n{user}" if system else user
            text = asyncio.run(self._ask(data, run_id, actor, tool, provider, run, prompt))
            return {"text": text[:MAX_CALLBACK_TEXT]}

        return ask

    async def _ask(self, data, run_id, actor, tool, provider_name, run, prompt):
        from nexus.adapters.ai.base import ExecutionContext

        payload = {"requester_nexus_id": actor} if actor else {}
        if self.studio.team:
            self.studio.team.assert_execution(actor)
            provider = self.studio.team.provider(provider_name, payload)
        else:
            provider = self.studio.provider_factory(provider_name)
        if inspect.isawaitable(provider):
            provider = await provider
        # No project files reach the model: the call runs in an empty directory.
        with tempfile.TemporaryDirectory(prefix="nexus-tool-model-") as directory:
            context = ExecutionContext(
                agent_name=f"tool:{tool}",
                prompt=prompt,
                workspace=Path(directory),
                model_override=run.get("model"),
                timeout=self.sandbox.profiles[data["profile"]].get("timeout", 30),
            )
            result = await self.studio.observability.invoke(
                provider, context, run_id, payload, provider_name
            )
        if not result.success:
            raise RuntimeError("The model call failed")
        return result.output or ""

    def discover(self, data):
        """Run --schema in the sandbox; store and return the review for this digest."""
        digest = package_digest(data["path"])
        tools = {}
        for executable in _executables(data["path"]):
            output = self._run(data, executable, {"mode": "schema", "config": data["config"]})
            try:
                found = json.loads(output["stdout"])["tools"]
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{executable} --schema did not print a tool schema") from exc
            if not isinstance(found, dict) or set(found) & set(tools):
                raise ValueError(f"{executable} declares no tools, or tools already declared")
            tools.update({name: (executable, schema) for name, schema in found.items()})
        if not 1 <= len(tools) <= 100:
            raise ValueError("A package declares between 1 and 100 tools")
        reviewed = {}
        for name, (executable, schema) in tools.items():
            if not TOOL_NAME.fullmatch(str(name)) or not isinstance(schema, dict):
                raise ValueError("The tool schema has an invalid tool name or entry")
            effect = schema.get("effect") or "side_effecting"  # undeclared is side-effecting
            if effect not in EFFECTS:
                raise ValueError(f"{name} declares an unknown effect")
            reviewed[name] = {
                "executable": executable,
                "description": str(schema.get("description") or "")[:4000],
                "parameters": schema.get("parameters")
                if isinstance(schema.get("parameters"), dict)
                else {"type": "object"},
                "effect": effect,
                "artifact_params": schema.get("artifact_params") or {},
                "config_schema": schema.get("config_schema") or [],
                "volume_params": schema.get("volume_params") or [],
                "timeout_seconds": schema.get("timeout_seconds"),
            }
        review = {"id": digest, "tools": reviewed}
        self.studio._write(self.studio._path("tool-package-reviews", digest), review)
        return {"digest": digest, "tools": reviewed}

    def review(self, data):
        """The stored review for this connection, checked against the package on disk."""
        if not data["digest"]:
            raise ValueError("Discover the package's tools and review them before enabling")
        path = self.studio._path("tool-package-reviews", data["digest"])
        if not path.exists():
            raise ValueError("Discover the package's tools and review them before enabling")
        if package_digest(data["path"]) != data["digest"]:
            # A refusal, not a failure: connectors pass PermissionError text through.
            raise PermissionError("The package changed since its review; discover its tools again")
        review = self.studio._read(path)
        if not data["tools"] or set(data["tools"]) - set(review["tools"]):
            raise ValueError("Select tools from the package's reviewed tools")
        if any(review["tools"][t]["effect"] != "read_only" for t in data["read_only_tools"]):
            raise ValueError("Only tools that declare read_only can run without approval")
        for name in data["tools"]:
            for field in review["tools"][name]["config_schema"]:
                key = field.get("key") if isinstance(field, dict) else None
                if field.get("required") and key not in data["config"] | data["config_env"]:
                    raise ValueError(f"{name} needs its {key} setting")
        if data["profile"] not in self.sandbox.profiles:
            raise ValueError("Configure the package's worker profile in private runtime settings")
        return review

    def call(self, data, actor, action, tool, arguments):
        if action == "discover":
            try:
                return self.discover(data)
            except ValueError as exc:
                # No secrets reach discovery, so the owner can see why the review failed
                # (connectors otherwise replace errors with a generic message).
                raise PermissionError(f"Discovery failed: {exc}") from exc
        review = self.review(data)
        if action == "list_operations":
            return [
                {
                    "tool": name,
                    "description": review["tools"][name]["description"],
                    "parameters": review["tools"][name]["parameters"],
                    "action": "read" if name in data["read_only_tools"] else "invoke",
                }
                for name in data["tools"]
            ]
        if tool not in data["tools"]:
            raise PermissionError("Choose one of this connection's enabled tools")
        if action == "read" and tool not in data["read_only_tools"]:
            raise PermissionError(f"{tool} may change things; run it as an approved action")
        return self._invoke(data, review, actor, tool, arguments)

    def _invoke(self, data, review, actor, tool, arguments):
        from nexus.core.studio_data_tools import current_run_id

        schema = review["tools"][tool]
        owner = {"nexus_id": actor} if actor else None
        args, files, metadata = dict(arguments), [], {}
        for param, info in schema["artifact_params"].items():
            if param not in args:
                continue
            values = args[param] if info.get("is_list") else [args[param]]
            if not isinstance(values, list):
                raise ValueError(f"{param} takes a list of artifact IDs")
            names = []
            for index, identity in enumerate(values):
                record = self.studio.collaboration.owned(
                    self.studio.catalog.get("artifacts", str(identity)), owner
                )
                filename = record["data"]["filename"]
                content = self.studio.artifacts.get(record)
                files.append(
                    {"filename": filename, "content_base64": base64.b64encode(content).decode()}
                )
                key = f"{param}[{index}]" if info.get("is_list") else param
                metadata[key] = {"filename": filename, "mime_type": "application/octet-stream"}
                names.append(filename)
            args[param] = names if info.get("is_list") else names[0]
        if len(files) > 5 or len({f["filename"] for f in files}) != len(files):
            raise ValueError("A tool call takes up to five artifacts with distinct filenames")
        config = dict(data["config"])
        for key, env in data["config_env"].items():
            if not os.getenv(env):
                raise PermissionError(f"Set {env} on this host for the tool's {key} setting")
            config[key] = os.environ[env]
        run_id = current_run_id.get() or ""
        runner = {
            "args": args,
            "tool_name": tool,
            "tool_config": config,
            "artifact_metadata": metadata,
            "volume_mounts": schema["volume_params"],
            "user_id": actor or "desktop",
            "session_id": run_id,
            "task_id": run_id,
            "app_name": "nexus",
        }
        output = self._run(
            data,
            schema["executable"],
            {"mode": "call", "runner_args": runner},
            files,
            self._model_callback(data, run_id, actor, tool),
        )
        if run_id:
            for line in output.get("status", [])[:MAX_STATUS_LINES]:
                self.studio.execution.record(run_id, "progress", message=f"{tool}: {line}")
        try:
            envelope = json.loads(output["stdout"])
        except ValueError as exc:
            raise ValueError(f"{tool} returned no result") from exc
        if not isinstance(envelope, dict) or envelope.get("error"):
            detail = str(envelope.get("error") if isinstance(envelope, dict) else "")
            raise ValueError(f"{tool} failed: {detail.splitlines()[0][:500] if detail else ''}")
        result = envelope.get("result") if isinstance(envelope.get("result"), dict) else {}
        if result.get("status") == "error":
            raise ValueError(f"{tool} reported an error: {str(result.get('message'))[:500]}")
        published = self.studio.data_tools.publish(output, owner, run_id or None)
        return {
            "status": result.get("status", "success"),
            "message": result.get("message") or result.get("text") or "",
            "data": result.get("data"),
            "artifacts": published["artifacts"],
        }
