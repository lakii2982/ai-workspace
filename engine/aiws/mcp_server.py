import atexit
from contextlib import contextmanager
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
import threading
from typing import Literal
from typing_extensions import NotRequired, TypedDict
from pydantic import ConfigDict, SkipValidation
from mcp.server.fastmcp import FastMCP, Context
from mcp.types import ToolAnnotations

from . import platform_runtime
from .service import READ_OPERATIONS

server=FastMCP('AI WorkSpace', instructions=(
    'On the first project request, call open_work before reading or writing business files. Pass the project name or job when the user states it; ask for the project once when unresolved. Continue the original request in this chat. Edit Office files with checkout_draft and '
    'commit_draft. Ask the user about a specific version before resolve_publication. '
    'Generalize a completed task into reusable variables and steps with save_scenario. '
    'Use apply_scenario to pin the revision. Permanent changes require user confirmation. '
    'prepare_work_context returns the project memory index: read only the notes whose '
    'description matters, and keep durable facts current with save_memory_note. '
    'When an AIWS tool fails unexpectedly or a scenario is blocked by the framework, '
    'ask the user once whether to report it; only after they agree call report_issue '
    'with confirm=true.'
))

class WorkingFile(TypedDict):
    """Project-relative path, or the workspace-relative path returned by a write; role may be 主稿."""
    __pydantic_config__ = ConfigDict(extra='allow')
    path: str
    role: NotRequired[str]

class ReviewedFile(TypedDict):
    __pydantic_config__ = ConfigDict(extra='allow')
    path: str
    observation_commit: str

class ContextPatch(TypedDict, total=False):
    """The only continuation fields accepted by save_work_checkpoint."""
    # Preserve unknown values for core validation: FastMCP must not silently
    # drop them before Jobs.validate_context can name the allowed alternatives.
    __pydantic_config__ = ConfigDict(extra='allow')
    working_on: str
    resume_note: str
    working_files: list[WorkingFile]
    memory_refs: list[str]
    reviewed_files: list[ReviewedFile]
    base_commit: str | None
    checkpoint_commit: str
    checkpoint_ref: str
READ_TIMEOUT = 60
WRITE_TIMEOUT = 180
OPERATION_TIMEOUTS = {
    'backup': 600, 'restore': 600, 'upgrade_core': 900,
    'resume_job': WRITE_TIMEOUT, 'resume_session': WRITE_TIMEOUT,
    'prepare_work_context': WRITE_TIMEOUT, 'read_result_page': WRITE_TIMEOUT,
}
# Keep standalone workspace lifecycle operations (init, create_project,
# upgrade, backup/restore, migration and reconciliation) off the shared worker.
# Index refreshes, full rollups, Git setup, and explicit repair can require lengthy scans.
# Generic result paging can repeat those reads, and issue reports can wait on GitHub.
WARM_OPERATIONS = frozenset({
    'compare_project_file', 'get_orchestration', 'get_project', 'list_decisions',
    'list_jobs', 'list_memory_notes', 'list_project_memory', 'list_projects',
    'list_scenarios', 'list_sent', 'read_handoff', 'read_memory_note',
    'read_project_file', 'read_project_memory', 'read_scenario',
    'read_sent_version', 'read_source', 'resolve_job', 'resume_job', 'resume_session',
    'accept_handoff', 'acknowledge_handoff', 'append_timeline', 'apply_scenario',
    'bind_session', 'checkout_draft', 'checkpoint_job', 'claim_job', 'commit_draft',
    'create_job', 'delete_memory_note', 'delete_work_file',
    'mark_context_read', 'move_work_file', 'open_work', 'prepare_handoff', 'publish_file',
    'receive_source', 'record_host_binding', 'record_sent', 'record_task_feedback',
    'release_job', 'renew_claim', 'request_publication', 'resolve_publication',
    'save_artifact', 'save_memory_note', 'save_orchestration', 'save_scenario',
    'save_work_checkpoint', 'update_project', 'write_work_file',
})


class WarmWorker:
    """A supervised service process which is never reused across workspaces."""
    def __init__(self):
        self.workspace = None
        self.process = None
        self.thread = None
        self.requests = self.replies = None
        self.lock = threading.Lock()

    def close(self):
        with self.lock:
            self._stop()

    def call(self, workspace, operation, args, timeout):
        with self.lock:
            try:
                self._start(workspace)
                self.requests.put(json.dumps([operation, args], ensure_ascii=False) + '\n')
                raw = self.replies.get(timeout=timeout)
                if raw is None:
                    raise EOFError
                return json.loads(raw)
            except Empty:
                self._stop()
                return {'ok': False, 'error': {
                    'code': 'TIMEOUT',
                    'message': f'{operation} exceeded {timeout}s; run doctor before retrying',
                }}
            except (EOFError, OSError, ValueError):
                self._stop()
                return {'ok': False, 'error': {
                    'code': 'ENTRY_UNAVAILABLE',
                    'message': 'Warm core worker stopped; read current state before retrying',
                }}

    def _start(self, workspace):
        if self.workspace == workspace and self.process is not None and self.process.poll() is None:
            return
        self._stop()
        process = subprocess.Popen(
            [sys.executable, '-m', 'aiws.warm_worker', workspace],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            encoding='utf-8', bufsize=1,
        )
        self.workspace, self.process = workspace, process
        self.requests, self.replies = Queue(), Queue()
        self.thread = threading.Thread(target=self._exchange,
                                       args=(process, self.requests, self.replies), daemon=True)
        self.thread.start()

    @staticmethod
    def _exchange(process, requests, replies):
        # Windows select() accepts sockets only. A dedicated thread also
        # lets the caller enforce a timeout on pipe writes and partial lines.
        try:
            with process.stdin, process.stdout:
                while (request := requests.get()) is not None:
                    process.stdin.write(request)
                    process.stdin.flush()
                    raw = process.stdout.readline()
                    if not raw:
                        raise EOFError
                    replies.put(raw)
        except (EOFError, OSError, ValueError):
            replies.put(None)

    def _stop(self):
        if self.process is None:
            return
        self.requests.put(None)
        try:
            self.process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=1)
        self.thread.join(timeout=0.2)
        self.workspace = self.process = self.thread = None
        self.requests = self.replies = None


warm_worker = WarmWorker()
atexit.register(warm_worker.close)


def timeout_for(operation):
    if operation in OPERATION_TIMEOUTS:
        return OPERATION_TIMEOUTS[operation]
    return READ_TIMEOUT if operation in READ_OPERATIONS else WRITE_TIMEOUT


def _launcher_paths(workspace):
    launcher = os.environ.get('AIWS_LAUNCHER')
    if launcher:
        path = Path(launcher).resolve()
        root = path.parents[1] if path.suffix.lower() == '.py' else path.parent
        state = root / '.aiws-releases' / 'workspaces' / platform_runtime.workspace_release_key(workspace)
        return root, state
    return None


@contextmanager
def _try_launcher_session(workspace):
    # A busy or uninitialized launcher must fall back to the timed subprocess.
    # Waiting here would put the session lock outside the operation timeout.
    try:
        paths = _launcher_paths(workspace)
        stream = (paths[1] / 'session.lock').open('r+b') if paths else None
    except (OSError, ValueError):
        yield False
        return
    if stream is None:
        yield True
        return
    with stream:
        try:
            if os.name == 'nt':
                handle = platform_runtime.msvcrt.get_osfhandle(stream.fileno())
                offset = platform_runtime.Overlapped()
                acquired = platform_runtime.lock_range(
                    handle, 0x0001, 0, 1, 0, platform_runtime.ctypes.byref(offset))  # LOCKFILE_FAIL_IMMEDIATELY
            else:
                fcntl = platform_runtime.fcntl
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                acquired = True
        except OSError:
            acquired = False
        yield acquired  # Closing the handle releases the shared lock.


def active_runtime_matches(workspace):
    """Avoid serving old code after the public launcher switches releases."""
    try:
        paths = _launcher_paths(workspace)
        if paths is None:
            return True
        root, state = paths
        journal = state / 'upgrade.json'
        if journal.exists():
            record = json.loads(journal.read_text(encoding='utf-8'))
            if not isinstance(record, dict) or record.get('phase') == 'activating':
                return False  # Only the launcher can recover a partial activation.
        marker = state / 'active'
        if not marker.exists():
            active = root
        else:
            version = marker.read_text(encoding='utf-8').strip()
            if len(version) != 40 or any(char not in '0123456789abcdef' for char in version):
                return False
            active = root / '.aiws-releases' / version
        return active.resolve() == Path(__file__).resolve().parents[2]
    except (OSError, ValueError):
        return False


def can_warm(operation, workspace):
    if operation not in WARM_OPERATIONS or not active_runtime_matches(workspace):
        return False
    try:
        from .core import Workspace
        from .remote_store import enabled

        return not enabled(Workspace(workspace))
    except Exception:
        return False


def launcher_arguments(launcher):
    path = Path(launcher)
    if os.name == 'nt' and path.suffix.lower() == '.py':
        python = path.parent / '.venv' / 'Scripts' / 'python.exe'
        return [str(python), '-X', 'utf8', launcher]
    return [launcher]


def invoke(operation,args,timeout=None):
    workspace=os.environ.get('AIWS_WORKSPACE')
    if not workspace:
        return {'ok':False,'error':{'code':'ENTRY_UNAVAILABLE','message':'AIWS_WORKSPACE is not set'}}
    limit=timeout or timeout_for(operation)
    if operation in WARM_OPERATIONS:
        with _try_launcher_session(workspace) as acquired:
            if acquired and can_warm(operation, workspace):
                return warm_worker.call(workspace, operation, args, limit)
    # A fresh process follows the public launcher after a release switch.
    launcher=os.environ.get('AIWS_LAUNCHER')
    entry=launcher_arguments(launcher) if launcher else [sys.executable,'-m','aiws']
    try:
        result=subprocess.run([*entry,'--workspace',workspace,'call',operation,'--params','-'],
                              input=json.dumps(args,ensure_ascii=False),
                              capture_output=True,encoding='utf-8',timeout=limit)
    except subprocess.TimeoutExpired:
        return {'ok':False,'error':{'code':'TIMEOUT','message':f'{operation} exceeded {limit}s; run doctor before retrying'}}
    except OSError as e:
        return {'ok':False,'error':{'code':'ENTRY_UNAVAILABLE','message':type(e).__name__}}
    try:
        return json.loads(result.stdout)
    except ValueError:
        return {'ok':False,'error':{'code':'ENTRY_UNAVAILABLE','message':'Invalid response from the core'}}


class SourceScope(TypedDict):
    """Keep the structured MCP schema for clients that send an explicit scope."""
    project_ids: list[str]
    include_company: bool
    include_professional: bool
    topic_ids: NotRequired[list[str]]


def source_scope(scope, project_id):
    """Accept exactly one of the original scope object or one selected project."""
    # The adapter preserves the MCP project_id shorthand and normalizes both
    # forms before dispatch. Core callers can also omit topic_ids directly.
    if scope is not None and project_id is not None:
        return None, {'ok':False,'error':{'code':'INVALID_ARGUMENT',
            'message':'Supply scope or project_id, not both'}}
    if scope is not None:
        if not isinstance(scope,dict):
            return None, {'ok':False,'error':{'code':'INVALID_ARGUMENT',
                'message':'scope must be an object'}}
        return {**scope, 'topic_ids':scope.get('topic_ids',[])}, None
    if not isinstance(project_id,str) or not project_id.strip():
        return None, {'ok':False,'error':{'code':'INVALID_ARGUMENT',
            'message':'Supply the original scope or one selected project_id'}}
    return dict(include_company=False,include_professional=False,
                project_ids=[project_id.strip()],topic_ids=[]), None

@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_projects(query:str='',limit:int=20,offset:int=0)->dict:
    """Discover stable project identities. Never infer project scope from the working directory."""
    return invoke('list_projects',dict(query=query,limit=limit,offset=offset))
@server.tool()
def search_sources(query:str,scope:SourceScope|None=None,limit:SkipValidation[int]=20,strict:bool=False,
                   project_id:str|None=None,offset:SkipValidation[int]=0)->dict:
    """Search either the original scope object (project_ids and both switches; topic_ids may be omitted) or one selected project_id from open_work. Do not combine them."""
    # Preserve pagination types so the core can return INVALID_ARGUMENT.
    resolved,error=source_scope(scope,project_id)
    return error or invoke('search_sources',dict(query=query,scope=resolved,limit=limit,strict=strict,offset=offset))
@server.tool()
def read_source(source_id:str,scope:SourceScope|None=None,expected_hash:str|None=None,
                project_id:str|None=None)->dict:
    """Re-read a locator using the original scope object (topic_ids may be omitted) or one selected project_id. Do not combine them."""
    resolved,error=source_scope(scope,project_id)
    return error or invoke('read_source',dict(source_id=source_id,scope=resolved,expected_hash=expected_hash))
@server.tool()
def create_job(title:str,goal:str,scope:dict,acceptance:list[str]|None=None,agent:str='agent',request_id:str|None=None)->dict:
    """Create persistent work, with explicit authorized scope."""
    return invoke('create_job',dict(title=title,goal=goal,scope=scope,acceptance=acceptance,agent=agent,request_id=request_id))
@server.tool()
def resume_job(jid:str,detail:Literal['brief','full']='brief',section:str|None=None,cursor:str|None=None,
               project_id:str|None=None)->dict:
    """Read the authoritative checkpoint. Use detail=full for a complete resume, or select
    work_context, memory, reading_queue, artifacts, or integrity and follow its next cursor.
    For tasks spanning multiple projects, use the selected project_id for project context.
    """
    args=dict(jid=jid,detail=detail)
    args.update({key:value for key,value in dict(section=section,cursor=cursor,project_id=project_id).items()
                 if value is not None})
    return invoke('resume_job',args)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def read_result_page(read_operation:str,arguments:dict,cursor:str|None=None)->dict:
    """Follow a read_result_page action to retrieve an exact result in path and value items.
    Use the returned continuation action to get the next page.
    """
    args=dict(read_operation=read_operation,arguments=arguments)
    if cursor is not None:
        args['cursor']=cursor
    return invoke('read_result_page',args)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def get_orchestration(jid:str)->dict:
    """Read the task revision and NEXT WorkGraph. Older tasks return orchestration=null."""
    return invoke('get_orchestration',dict(jid=jid))

@server.tool()
def save_orchestration(jid:str,revision:int,plan:dict,lease_token:str|None=None)->dict:
    """Save the original NEXT WorkGraph with task revision CAS and the current lease when required."""
    return invoke('save_orchestration',dict(jid=jid,revision=revision,plan=plan,lease_token=lease_token))

@server.tool()
def checkpoint_job(jid:str,revision:int,patch:dict,reopen:bool=False,lease_token:str|None=None)->dict:
    """Compare revision and persist checkpoint; explicit reopen required for completed work."""
    return invoke('checkpoint_job',dict(jid=jid,revision=revision,patch=patch,reopen=reopen,lease_token=lease_token))
@server.tool()
def record_task_feedback(jid:str,feedback:str,lease_token:str|None=None)->dict:
    """Keep a one-time user instruction on this task only. Use project memory for enduring conventions."""
    return invoke('record_task_feedback',dict(jid=jid,feedback=feedback,lease_token=lease_token))
@server.tool()
def prepare_handoff(jid:str,note:str,requested_agent:str='',independent_review:bool=False)->dict:
    """Prepare files and review notes for manual handoff. No external application is contacted."""
    return invoke('prepare_handoff',dict(jid=jid,note=note,requested_agent=requested_agent,independent_review=independent_review))
@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def read_handoff(jid:str,handoff_id:str)->dict:
    """Read a portable handoff package before choosing whether to accept it."""
    return invoke('read_handoff',dict(jid=jid,handoff_id=handoff_id))
@server.tool()
def accept_handoff(jid:str,handoff_id:str,session_id:str)->dict:
    """Record a bound AIWS session's claim. It does not prove external delivery or human receipt."""
    return invoke('accept_handoff',dict(jid=jid,handoff_id=handoff_id,session_id=session_id))
@server.tool()
def acknowledge_handoff(jid:str,handoff_id:str,note:str,confirm:bool=False)->dict:
    """Record an explicit human acknowledgement separately from an AIWS session claim."""
    return invoke('acknowledge_handoff',dict(jid=jid,handoff_id=handoff_id,note=note,confirm=confirm))
@server.tool()
def save_artifact(jid:str,relative:str,content:str|None=None,content_base64:str|None=None,expected_hash:str|None=None,confirm:bool=False,purpose:str='draft',lease_token:str|None=None)->dict:
    """Save text/binary with expected SHA256. confirm=true only after actual user authorization to publish formal knowledge."""
    return invoke('save_artifact',dict(jid=jid,relative=relative,content=content,content_base64=content_base64,expected_hash=expected_hash,confirm=confirm,purpose=purpose,lease_token=lease_token))

@server.tool()
def receive_source(jid:str,project_id:str,name:str,content:str|None=None,content_base64:str|None=None,copy_id:str|None=None,expected_hash:str|None=None,confirm:bool=False,lease_token:str|None=None,source_ref:str|None=None)->dict:
    """File real attachment bytes into 项目/资料. Use exactly one of text, base64, or an authorized checkout copy_id; no arbitrary host path is accepted. Identical bytes replay without changes; different bytes need confirm=true and the current expected_hash."""
    return invoke('receive_source',dict(jid=jid,project_id=project_id,name=name,content=content,content_base64=content_base64,copy_id=copy_id,expected_hash=expected_hash,confirm=confirm,lease_token=lease_token,source_ref=source_ref))

def main():server.run(transport='stdio')

@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_jobs(project_id:str|None=None,query:str='',
              status:Literal['new','in_progress','review','blocked','completed','cancelled','active','all']|None='active',
              limit:int=20,offset:int=0)->dict:
    """Find tasks using bounded summaries. status selects one workflow state;
    'active' (default) means not completed/cancelled, while 'all' or null applies
    no status filter. Unknown values return INVALID_ARGUMENT. Multiple matches
    require disambiguation."""
    return invoke('list_jobs',dict(project_id=project_id,query=query,status=status,limit=limit,offset=offset))

@server.tool()
def claim_job(jid:str,owner:str,revision:int,ttl:int=1800)->dict:
    """Claim before writes. Keep the returned lease token for checkpoint/save/release."""
    return invoke('claim_job',dict(jid=jid,owner=owner,revision=revision,ttl=ttl))

@server.tool()
def renew_claim(jid:str,revision:int,token:str,ttl:int=1800)->dict:
    return invoke('renew_claim',dict(jid=jid,revision=revision,token=token,ttl=ttl))

@server.tool()
def release_job(jid:str,revision:int,token:str,next_steps:list[str])->dict:
    return invoke('release_job',dict(jid=jid,revision=revision,token=token,next_steps=next_steps))

@server.tool()
def resolve_job(project:str|None=None,query:str='',jid:str|None=None)->dict:
    """Exact project name/alias/ID followed by scoped task lookup. Never guess ambiguity."""
    return invoke('resolve_job',dict(project=project,query=query,jid=jid))

@server.tool()
def open_work(intent:str,project:str|None=None,jid:str|None=None,session_id:str|None=None,query:str='',request_id:str|None=None,create_project:bool=False,new_task:bool=False)->dict:
    """Single chat entry: explicit project/alias, bound session or jid opens the work; otherwise bounded candidates with the original intent and no writes. New project/task only via explicit create_project/new_task, and new_task needs a stable request_id reused verbatim on retry."""
    return invoke('open_work',dict(intent=intent,project=project,jid=jid,session_id=session_id,query=query,request_id=request_id,create_project=create_project,new_task=new_task))

@server.tool()
def bind_session(session_id:str,jid:str)->dict:
    return invoke('bind_session',dict(session_id=session_id,jid=jid))

@server.tool()
def resume_session(session_id:str)->dict:
    return invoke('resume_session',dict(session_id=session_id))

@server.tool()
def write_work_file(jid:str,project_id:str,name:str,content:str,kind:str='draft',expected_hash:str|None=None,lease_token:str|None=None)->dict:
    return invoke('write_work_file',dict(jid=jid,project_id=project_id,name=name,content=content,kind=kind,expected_hash=expected_hash,lease_token=lease_token))

@server.tool()
def move_work_file(jid:str,project_id:str,source:str,target_kind:str,name:str|None=None,expected_hash:str|None=None,lease_token:str|None=None)->dict:
    """Move a draft into process material (or back) without changing its bytes. expected_hash is required."""
    return invoke('move_work_file',dict(jid=jid,project_id=project_id,source=source,target_kind=target_kind,name=name,expected_hash=expected_hash,lease_token=lease_token))


@server.tool()
def delete_work_file(jid:str,project_id:str,relative:str,expected_hash:str|None=None,lease_token:str|None=None)->dict:
    """Delete a draft or process file; published deliverables cannot be deleted. expected_hash is required."""
    return invoke('delete_work_file',dict(jid=jid,project_id=project_id,relative=relative,expected_hash=expected_hash,lease_token=lease_token))

@server.tool()
def recover_artifacts(jid:str,lease_token:str|None=None)->dict:
    """Recover an intact file committed before its task artifact manifest was saved."""
    return invoke('recover_artifacts',dict(jid=jid,lease_token=lease_token))


@server.tool()
def publish_file(jid:str,project_id:str,source:str,source_hash:str,name:str,expected_hash:str|None=None,confirm:bool=False,lease_token:str|None=None)->dict:
    """Publish only a specifically approved source hash; previous file goes to history."""
    return invoke('publish_file',dict(jid=jid,project_id=project_id,source=source,source_hash=source_hash,name=name,expected_hash=expected_hash,confirm=confirm,lease_token=lease_token))

@server.tool()
def append_timeline(project_id:str,event_id:str,event_date:str,record_date:str,kind:Literal['fact','plan','recommendation','unconfirmed','decision'],summary:str,status:str,impact:str,owner:str,next_action:str,sources:list[str],expected_hash:str|None=None,memory:dict|None=None)->dict:
    """Record a significant milestone. Read 记忆/TIMELINE.md via read_project_file first and pass its sha256 as expected_hash."""
    return invoke('append_timeline',dict(project_id=project_id,event_id=event_id,event_date=event_date,record_date=record_date,kind=kind,summary=summary,status=status,impact=impact,owner=owner,next_action=next_action,sources=sources,expected_hash=expected_hash,memory=memory))

@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def get_project(project_id:str)->dict:
    return invoke('get_project',dict(project_id=project_id))

@server.tool()
def update_project(project_id:str,expected_hash:str,patch:dict)->dict:
    return invoke('update_project',dict(project_id=project_id,expected_hash=expected_hash,patch=patch))

@server.tool()
def prepare_work_context(project_id:str|None=None,jid:str|None=None,session_id:str|None=None,intent:str='',detail:str='brief')->dict:
    """Start project work here: discover file changes, current decisions, main draft and unread inputs. Read relevant files before editing."""
    return invoke('prepare_work_context',dict(project_id=project_id,jid=jid,session_id=session_id,intent=intent,detail=detail))

@server.tool()
def initialize_project_git(project_id:str)->dict:
    """Enable project-local Git snapshots without changing the framework repository."""
    return invoke('initialize_project_git',dict(project_id=project_id))

@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def get_project_overview(project_id:str,detail:str='brief')->dict:
    return invoke('get_project_overview',dict(project_id=project_id,detail=detail))

@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_project_memory(project_id:str,query:str='',categories:list[str]|None=None,view:str='current',limit:int=20,offset:int=0)->dict:
    """Find current project decisions and reasons before choosing or changing an approach."""
    return invoke('list_project_memory',dict(project_id=project_id,query=query,categories=categories,view=view,limit=limit,offset=offset))

@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def read_project_memory(project_id:str,event_id:str,include_history:bool=True)->dict:
    return invoke('read_project_memory',dict(project_id=project_id,event_id=event_id,include_history=include_history))

@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_memory_notes(project_id:str,query:str='',types:list[str]|None=None,detail:str='index',limit:int=20,offset:int=0)->dict:
    """Recall durable project memories from their index; read only the notes whose description matters."""
    return invoke('list_memory_notes',dict(project_id=project_id,query=query,types=types,detail=detail,limit=limit,offset=offset))

@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def read_memory_note(project_id:str,name:str)->dict:
    """Read one memory note with its links, backlinks and current hash."""
    return invoke('read_memory_note',dict(project_id=project_id,name=name))

@server.tool()
def save_memory_note(project_id:str,name:str,description:str,type:str,content:str,source:str|None=None,expected_hash:str|None=None)->dict:
    """Create or update one durable project memory; source may point at the timeline event it distills (event:<ID>). Pass expected_hash when the note exists."""
    return invoke('save_memory_note',dict(project_id=project_id,name=name,description=description,type=type,content=content,source=source,expected_hash=expected_hash))

@server.tool()
def delete_memory_note(project_id:str,name:str,expected_hash:str|None=None)->dict:
    """Delete a memory that is wrong or no longer true; expected_hash must match the current file."""
    return invoke('delete_memory_note',dict(project_id=project_id,name=name,expected_hash=expected_hash))

@server.tool()
def read_project_file(project_id:str,path:str,commit:str|None=None)->dict:
    """Read actual current or observed file content. Accepts a project-relative path or the file path returned by a workspace write; returns the source SHA-256."""
    return invoke('read_project_file',dict(project_id=project_id,path=path,commit=commit))

@server.tool()
def compare_project_file(project_id:str,path:str,before:str,after:str|None=None)->dict:
    return invoke('compare_project_file',dict(project_id=project_id,path=path,before=before,after=after))

@server.tool()
def mark_context_read(jid:str,observation_commit:str,paths:list[str],lease_token:str|None=None)->dict:
    """Acknowledge only paths actually read at this observed version. Saving is not reading."""
    return invoke('mark_context_read',dict(jid=jid,observation_commit=observation_commit,paths=paths,lease_token=lease_token))

@server.tool()
def save_work_checkpoint(jid:str,revision:int,context_patch:ContextPatch|None=None,patch:dict|None=None,lease_token:str|None=None)->dict:
    """After saving files, pass the write/commit response's job_revision. For one draft, omit context_patch or use working_files=[{'path':'工作/.../工作稿/报价.md','role':'主稿'}] (or the returned workspace path); core derives hashes. Unknown keys are rejected with allowed alternatives."""
    return invoke('save_work_checkpoint',dict(jid=jid,revision=revision,context_patch=context_patch,patch=patch,lease_token=lease_token))


@server.tool()
def create_project(name:str)->dict:
    """Create a project in this workspace."""
    return invoke("create_project", locals())


@server.tool()
def checkout_draft(jid:str,project_id:str,name:str,lease_token:str|None=None,create:bool=False)->dict:
    """Edit only the returned private copy; commit it by ID."""
    return invoke("checkout_draft", locals())


@server.tool()
def commit_draft(jid:str,copy_id:str,lease_token:str|None=None)->dict:
    """Commit the edited copy if the main draft still has its original version."""
    return invoke("commit_draft", locals())


@server.tool()
def request_publication(jid:str,project_id:str,name:str,target_name:str,reason:str,lease_token:str|None=None)->dict:
    """Request human review of a saved draft version."""
    return invoke("request_publication", locals())


@server.tool()
def resolve_publication(jid:str,project_id:str,decision_id:str,approve:bool,source_hash:str,note:str='',lease_token:str|None=None)->dict:
    """Record the human decision and publish only the approved version."""
    return invoke("resolve_publication", locals())


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_decisions(project_id:str,jid:str|None=None,state:str|None=None,limit:int=20,offset:int=0,
                   decision_id:str|None=None)->dict:
    """Find publication decisions or read the complete record for a decision_id."""
    args=dict(project_id=project_id,jid=jid,state=state,limit=limit,offset=offset)
    if decision_id is not None:
        args['decision_id']=decision_id
    return invoke('list_decisions',args)


@server.tool()
def record_sent(jid:str,project_id:str,name:str,source_hash:str,channel:str='',evidence_path:str|None=None,evidence_hash:str|None=None,lease_token:str|None=None)->dict:
    """Record a user's already-sent published version. A verified local receipt file is optional. This never sends anything."""
    return invoke("record_sent", locals())


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_sent(project_id:str,jid:str|None=None,name:str|None=None,source_hash:str|None=None,
              limit:int=20,offset:int=0,sent_id:str|None=None)->dict:
    """Find records of versions the user reported as sent, or read one by sent_id."""
    args=dict(project_id=project_id,jid=jid,name=name,source_hash=source_hash,limit=limit,offset=offset)
    if sent_id is not None:
        args['sent_id']=sent_id
    return invoke('list_sent',args)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def read_sent_version(project_id:str,sent_id:str)->dict:
    """Read the exact current or archived bytes of a recorded sent version."""
    return invoke("read_sent_version", locals())


@server.tool()
def save_scenario(jid:str,title:str,instructions:str,reason:str,confirmed:bool=False,expected_version:int=0,scenario_id:str|None=None,lease_token:str|None=None)->dict:
    """Store reusable instructions with case-specific details replaced by variables."""
    return invoke("save_scenario", locals())


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def read_scenario(scenario_id:str,version:int|None=None)->dict:
    """Read an exact revision of a personal workflow."""
    return invoke("read_scenario", locals())


@server.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False))
def list_scenarios(limit:int=20,offset:int=0)->dict:
    """Browse available personal workflows."""
    return invoke("list_scenarios", locals())


@server.tool()
def apply_scenario(jid:str,scenario_id:str,version:int|None=None,lease_token:str|None=None)->dict:
    """Bind the workflow revision to the task and return its instructions."""
    return invoke("apply_scenario", locals())


@server.tool()
def upgrade_core()->dict:
    """Upgrade this employee installation from the repository's main release after the user requests it."""
    launcher = os.environ.get('AIWS_LAUNCHER')
    if not launcher:
        return {'ok': False, 'error': {'code': 'ENTRY_UNAVAILABLE', 'message': 'Start MCP through aiws --mcp'}}
    try:
        result = subprocess.run([*launcher_arguments(launcher), 'upgrade'],
                                capture_output=True, encoding='utf-8', timeout=900)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': {'code': 'TIMEOUT', 'message': 'Upgrade exceeded 900s; run doctor before retrying'}}
    except OSError as error:
        return {'ok': False, 'error': {'code': 'ENTRY_UNAVAILABLE', 'message': type(error).__name__}}
    try:
        return json.loads(result.stdout)
    except ValueError:
        return {'ok': False, 'error': {'code': 'UPGRADE_FAILED', 'message': result.stderr[-1000:]}}

@server.tool()
def verify_desktop_binding(ctx: Context) -> dict:
    """Verify this desktop session reaches its intended workspace. Report the workspace path to the user."""
    info = ctx.session.client_params.clientInfo
    return invoke("record_host_binding", {"client": info.name, "version": info.version})


@server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=True))
def report_issue(title:str,details:str,steps:list[str]|None=None,expected:str='',component:str='',confirm:bool=False,include_environment:bool=True,ctx:Context=None)->dict:
    """Report a framework problem to the upstream repository after the user agrees. Call once without confirm to preview the issue, show it to the user, then call again with confirm=true."""
    client=''
    if ctx is not None:
        try:
            info=ctx.session.client_params.clientInfo
            client=f'{info.name} {info.version}'
        except Exception:
            client=''
    return invoke('report_issue',dict(title=title,details=details,steps=steps,expected=expected,component=component,confirm=confirm,include_environment=include_environment,client=client))
