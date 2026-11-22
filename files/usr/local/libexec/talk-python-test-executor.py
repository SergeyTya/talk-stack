#!/usr/bin/python3 -I
"""Privileged bridge-only executor: fixed test and immutable, explicitly approved scripts."""
import hashlib,json,os,pwd,re,socket,socketserver,struct,subprocess,threading,time,uuid
from pathlib import Path
SOCKET=Path('/run/talk-python-executor/control.sock')
STATE=Path('/var/lib/talk-python-executor')
TEST_CODE="import json, os, pwd\nprint(json.dumps({'user': pwd.getpwuid(os.getuid()).pw_name, 'uid': os.getuid(), 'euid': os.geteuid(), 'cwd': os.getcwd(), 'result': sum(i*i for i in range(1,11))}, ensure_ascii=False))\n"
LOCK=threading.RLock()
RUNNING=threading.Lock()

def path_for(key):
    if not isinstance(key,str) or not re.fullmatch('[a-f0-9]{32}',key):raise ValueError('Invalid request ID')
    return STATE/(key+'.json')
def write(key,data):
    temporary=STATE/('.tmp-'+uuid.uuid4().hex)
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(data,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path_for(key))
        directory=os.open(STATE,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(directory)
        finally:os.close(directory)
    finally:temporary.unlink(missing_ok=True)
def unit_for(key):
    path_for(key)
    return 'talk-python-approved-test-'+key+'.service'
def load(key):
    path=path_for(key)
    if path.is_symlink():raise ValueError('Unsafe state')
    return json.loads(path.read_text()) if path.exists() else {'status':'not_started'}
def command(key):
    properties=['User=opencode','Group=opencode','WorkingDirectory=/home/opencode/workspace',
        'RuntimeMaxSec=30s','MemoryMax=512M','TasksMax=64','LimitCPU=15','LimitFSIZE=33554432',
        'LimitNOFILE=64','LimitCORE=0','NoNewPrivileges=yes','KillMode=control-group',
        'TimeoutStopSec=2s','UMask=0077']
    result=['/usr/bin/systemd-run','--quiet','--pipe','--wait','--collect','--service-type=exec',
            '--unit='+unit_for(key)]
    result+=['--property='+value for value in properties]
    result+=['--setenv=HOME=/home/opencode','--setenv=PATH=/usr/bin:/bin','--setenv=LANG=C.UTF-8',
             '--','/usr/bin/python3','-I','-c',TEST_CODE]
    return result

def dispatch_fixed(request):
    if request=={'action':'ping'}:
        return {'status':'ready','mode':'fixed-test-only','sha256':hashlib.sha256(TEST_CODE.encode()).hexdigest()}
    if not isinstance(request,dict) or set(request)!={'action','id'}:raise ValueError('Unsupported request shape')
    action=request['action'];key=request['id'];path_for(key)
    if action=='status':
        with LOCK:return load(key)
    if action=='cancel':
        with LOCK:
            previous=load(key)
            if previous.get('status')=='not_started':
                result={'status':'cancelled','message':'Cancelled before start'};write(key,result);return result
            if previous.get('status')!='running':return previous
            previous['cancel_requested']=True;write(key,previous)
        # A cancellation can race with creation of the transient unit.
        for _ in range(10):
            stopped=subprocess.run(['/usr/bin/systemctl','stop',unit_for(key)],capture_output=True,timeout=5)
            if stopped.returncode==0:break
            with LOCK:
                if load(key).get('status')!='running':break
            time.sleep(0.2)
        with LOCK:return load(key)
    if action!='execute':raise ValueError('Unsupported action')
    if not RUNNING.acquire(blocking=False):return {'status':'busy','message':'No execution started'}
    try:
        with LOCK:
            previous=load(key)
            if previous.get('status')!='not_started':return previous
            write(key,{'status':'running','created':time.time()})
        try:
            with LOCK:cancelled=load(key).get('cancel_requested',False)
            if cancelled:result={'status':'cancelled','message':'Cancelled before start'}
            else:
                completed=subprocess.run(command(key),stdin=subprocess.DEVNULL,capture_output=True,
                    text=True,timeout=40,env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8'})
                result={'status':'ok' if completed.returncode==0 else 'error','exit_code':completed.returncode,
                        'stdout':completed.stdout[:8192],'stderr':completed.stderr[:8192]}
                if result['status']=='ok':
                    identity=json.loads(result['stdout'])
                    expected=pwd.getpwnam('opencode').pw_uid
                    if identity.get('uid')!=expected or identity.get('euid')!=expected or identity.get('user')!='opencode':
                        result={'status':'error','message':'Unexpected execution identity'}
        except subprocess.TimeoutExpired:
            subprocess.run(['/usr/bin/systemctl','stop',unit_for(key)],capture_output=True,timeout=10)
            result={'status':'unknown','message':'Execution deadline exceeded; do not retry'}
        except Exception as error:
            result={'status':'unknown','message':type(error).__name__+'; do not retry'}
        with LOCK:
            result['cancel_requested']=load(key).get('cancel_requested',False)
            result['finished']=time.time();write(key,result)
        print('Fixed system Python test:',result['status'],flush=True)
        return result
    finally:RUNNING.release()


# Approved-script protocol v1. Only the trusted bridge can access this socket.
import selectors,unicodedata
PROTOCOL='approved-scripts-v1'
POLICY='opencode-host-v1'

def payload_hash(code,args):
    return hashlib.sha256(json.dumps({'code':code,'args':args,'policy':POLICY},
        ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def validate_payload(code,args):
    if not isinstance(code,str) or not 0<len(code.encode('utf-8'))<=4096:raise ValueError('Script limit is 4096 UTF-8 bytes')
    if any(unicodedata.category(c) in ('Cc','Cf','Cs') and c not in '\n\t' for c in code):
        raise ValueError('Control/invisible characters not accepted')
    if not isinstance(args,list) or len(args)>32 or any(not isinstance(a,str) or '\x00' in a for a in args):
        raise ValueError('Invalid arguments')
    if len(json.dumps(args).encode())>2048:raise ValueError('Arguments exceed limit')
    return payload_hash(code,args)

def public_result(record):
    if record.get('result') is not None:return record['result']
    return {'status':record['status'],'digest':record.get('digest'),'expires':record.get('expires')}

def stop_approved(key):
    return subprocess.run(['/usr/bin/systemctl','stop',unit_for(key)],
                          capture_output=True,timeout=8)

def run_approved(key,record):
    if not RUNNING.acquire(blocking=False):return {'status':'busy','message':'No execution started'}
    process=None;selector=selectors.DefaultSelector()
    try:
        with LOCK:
            current=load(key)
            if current.get('status')!='prepared':return public_result(current)
            if current['expires']<=time.time():
                current['status']='expired';write(key,current);return public_result(current)
            if validate_payload(current['code'],current['args'])!=current['digest']:
                raise ValueError('Prepared payload integrity failure')
            current['status']='running';current['started']=time.time();write(key,current)
        result=None
        with LOCK:cancelled=load(key).get('cancel_requested',False)
        if cancelled:result={'status':'cancelled','message':'Cancelled before launch'}
        else:
            args=command(key);separator=args.index('--')
            args=args[:separator]+['--setenv=OPENBLAS_NUM_THREADS=1','--setenv=OMP_NUM_THREADS=1',
                '--','/usr/bin/python3','-I','-',*current['args']]
            process=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                close_fds=True,env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8'})
            try:process.stdin.write(current['code'].encode());process.stdin.close()
            except BrokenPipeError:process.stdin.close()
            for name,stream in (('stdout',process.stdout),('stderr',process.stderr)):
                os.set_blocking(stream.fileno(),False);selector.register(stream,selectors.EVENT_READ,name)
            output={'stdout':bytearray(),'stderr':bytearray()};total=0;reason=None;deadline=time.monotonic()+40
            while selector.get_map():
                if time.monotonic()>=deadline:reason='unknown';break
                for event,_ in selector.select(timeout=min(.2,max(0,deadline-time.monotonic()))):
                    chunk=os.read(event.fileobj.fileno(),8192)
                    if not chunk:selector.unregister(event.fileobj);continue
                    take=min(len(chunk),32768-total);output[event.data].extend(chunk[:take]);total+=take
                    if take<len(chunk):reason='output_limit';break
                if reason:break
            if reason:stop_approved(key)
            try:exit_code=process.wait(timeout=max(.2,deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                reason='unknown';stop_approved(key);process.kill();exit_code=process.wait(timeout=3)
            result={'status':reason or ('ok' if exit_code==0 else 'error'),'exit_code':exit_code,
                    'stdout':output['stdout'].decode('utf-8','replace'),
                    'stderr':output['stderr'].decode('utf-8','replace'),'digest':current['digest']}
        with LOCK:
            current=load(key);result['cancel_requested']=current.get('cancel_requested',False)
            current['status']=result['status'];current['result']=result;current['finished']=time.time();write(key,current)
        print('Approved system Python:',result['status'],flush=True)
        return result
    except Exception as error:
        if process is not None:
            try:stop_approved(key)
            except Exception:pass
        with LOCK:
            current=load(key)
            result={'status':'unknown','message':type(error).__name__+'; do not retry'}
            current['status']='unknown';current['result']=result;write(key,current)
        return result
    finally:
        selector.close()
        if process is not None:
            if process.poll() is None:
                try:stop_approved(key)
                except Exception:pass
                process.kill()
            try:process.wait(timeout=3)
            except subprocess.TimeoutExpired:pass
            for stream in (process.stdin,process.stdout,process.stderr):stream.close()
        RUNNING.release()

def dispatch(request):
    if request=={'action':'ping'}:
        reply=dispatch_fixed(request);reply['mode']=PROTOCOL;reply['policy']=POLICY
        return reply
    if not isinstance(request,dict):raise ValueError('Invalid request')
    if request.get('action')=='prepare':
        if set(request)!={'action','id','code','args'}:raise ValueError('Invalid preparation shape')
        key=request['id'];path_for(key);digest=validate_payload(request['code'],request['args'])
        with LOCK:
            existing=load(key)
            if existing['status']!='not_started':
                if existing.get('kind')!='script' or existing.get('digest')!=digest:
                    raise ValueError('Request ID already used for a different payload')
                return public_result(existing)
            record={'kind':'script','status':'prepared','code':request['code'],'args':request['args'],
                    'digest':digest,'created':time.time(),'expires':time.time()+600}
            write(key,record)
        return public_result(record)
    if set(request)!={'action','id'}:raise ValueError('Invalid request shape')
    key=request['id'];path_for(key)
    with LOCK:record=load(key)
    if record.get('kind')!='script':return dispatch_fixed(request)
    action=request['action']
    if action=='status':return public_result(record)
    if action=='execute':return run_approved(key,record)
    if action!='cancel':raise ValueError('Unknown action')
    with LOCK:
        record=load(key)
        if record['status']=='prepared':
            record['status']='cancelled';record['result']={'status':'cancelled','message':'Cancelled before launch'}
            write(key,record);return public_result(record)
        if record['status']!='running':return public_result(record)
        record['cancel_requested']=True;write(key,record)
    for _ in range(15):
        stopped=stop_approved(key)
        if stopped.returncode==0:break
        with LOCK:
            if load(key)['status']!='running':break
        time.sleep(.2)
    with LOCK:return public_result(load(key))

class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(50)
        _,uid,_=struct.unpack('3i',self.connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid not in (0,pwd.getpwnam('talkbot').pw_uid):return
        try:
            line=self.rfile.readline(32769)
            if len(line)>32768 or not line.endswith(b'\n'):raise ValueError('Invalid packet')
            result=dispatch(json.loads(line))
        except Exception as error:result={'status':'error','message':type(error).__name__}
        self.wfile.write(json.dumps(result,ensure_ascii=False).encode()+b'\n')

class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads=True

def main():
    os.umask(0o077)
    if os.geteuid()!=0:raise SystemExit('Executor service must be started by systemd as root')
    for path in STATE.glob('*.json'):
        if not re.fullmatch(r'[a-f0-9]{32}\.json',path.name):continue
        key=path.stem;data=load(key)
        if data.get('status')=='running':
            subprocess.run(['/usr/bin/systemctl','stop',unit_for(key)],capture_output=True,timeout=10)
            data['status']='unknown';data['result']={'status':'unknown','message':'Executor restarted; no automatic retry'};write(key,data)
    SOCKET.unlink(missing_ok=True)
    server=Server(str(SOCKET),Handler);SOCKET.chmod(0o660)
    print('Approved-script executor ready',flush=True)
    server.serve_forever()
if __name__=='__main__':main()
