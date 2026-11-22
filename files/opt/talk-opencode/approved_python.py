"""Human approval workflow. Ingress cannot execute; only authenticated reactions can."""
import fcntl,hashlib,json,os,pwd,re,secrets,socket,socketserver,stat,struct,threading,time,unicodedata
from pathlib import Path
from approval_probe import authorized,text,send_message
from room_context import allowed_rooms,room_context
FOLDER=Path.home()/'.config/talk-opencode/python-requests'
SOCKET='/var/lib/talk-image-outbox/python-request.sock'
EXECUTOR='/run/talk-python-executor/control.sock'
LOCK=threading.RLock()
CAPS_LOCK=threading.RLock()
CAPS={}
CONFIG=None
POLICY='opencode-host-v1'

def digest(code,args):
    return hashlib.sha256(json.dumps({'code':code,'args':args,'policy':POLICY},ensure_ascii=False,
        sort_keys=True,separators=(',',':')).encode()).hexdigest()
def validate(code,args,reason):
    if not isinstance(code,str) or not 0<len(code.encode())<=4096:raise ValueError('Script maximum 4096 UTF-8 bytes')
    if any(unicodedata.category(c) in ('Cc','Cf','Cs') and c not in '\n\t' for c in code):
        raise ValueError('Invisible/control characters in code')
    compile(code,'<approval-request>','exec')
    if not isinstance(args,list) or len(args)>32 or any(not isinstance(a,str) or '\x00' in a for a in args):
        raise ValueError('Invalid script arguments')
    if len(json.dumps(args).encode())>2048:raise ValueError('Arguments exceed limit')
    if not isinstance(reason,str) or not 1<=len(reason)<=300:raise ValueError('Reason must be 1..300 characters')
    return digest(code,args)
def save(path,data):
    temporary=FOLDER/('.tmp-'+secrets.token_hex(12))
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(data,stream,ensure_ascii=False);stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,path)
        directory=os.open(FOLDER,os.O_RDONLY|os.O_DIRECTORY)
        try:os.fsync(directory)
        finally:os.close(directory)
    finally:temporary.unlink(missing_ok=True)
def records():
    for path in FOLDER.glob('*.json'):
        if re.fullmatch(r'[a-f0-9]{32}\.json',path.name) and not path.is_symlink():
            yield path,json.loads(path.read_text())
def locked(action):
    with LOCK:
        fd=os.open(FOLDER/'.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'a') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX);return action()
def rpc(action,key=None,**extra):
    request={'action':action,**extra}
    if key is not None:request['id']=key
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(55);client.connect(EXECUTOR);client.sendall(json.dumps(request,ensure_ascii=False).encode()+b'\n')
        with client.makefile('rb') as stream:line=stream.readline(262145)
    if len(line)>262144 or not line.endswith(b'\n'):raise ValueError('Executor receipt missing; no retry')
    result=json.loads(line)
    if not isinstance(result,dict):raise ValueError('Invalid executor receipt')
    return result

def new_ticket(room):
    if room not in allowed_rooms():raise ValueError('Unknown room')
    from approved_resume import capture_origin
    origin=capture_origin(room)
    with CAPS_LOCK:
        for key in list(CAPS):
            if CAPS[key]['expires']<=time.monotonic():del CAPS[key]
        key=secrets.token_hex(24);CAPS[key]={'room':room,'expires':time.monotonic()+180,'used':False,'origin':origin}
    return key
def close_ticket(key):
    with CAPS_LOCK:CAPS.pop(key,None)
def instructions(key):
    return ('\n[Системный Python: только через согласование]\n'
        'Обычный режим — talk-python в песочнице. Ошибка импорта или таймаут сами по себе не основание обходить её. '
        'Если действительно нужны сеть или файлы вне песочницы, сначала создай UTF-8 .py в workspace '
        '(максимум 4096 байт) и запроси один запуск: /usr/local/bin/talk-python-request --ticket '+key+
        ' --file /home/opencode/workspace/ИМЯ.py --reason "Зачем нужен доступ вне песочницы". '
        'Аргументы скрипта при необходимости передавай после --. '
        'Это только запрос: при status=pending_approval заверши текущий ответ, не ожидай реакцию и не утверждай, '
        'что код выполнен. Напиши, что требуется согласование. Не запускай тот же код другими способами. '
        'Не повторяй запрос автоматически после отказа, ошибки или неизвестного исхода. '
        'Секреты не включай в код, аргументы или вывод. Пользователь увидит полный код и аргументы. '
        'Код запускается как opencode, без sudo, с сетью и доступными этому пользователю файлами. '
        'Согласованный код подаётся через stdin: не рассчитывай на исходный __file__ или интерактивный ввод. '
        'Импортируемые изменяемые файлы и загружаемый код НЕ фиксируются вместе со скриптом: '
        'не подгружай такой код, если пользователь не согласовал этот риск. '
        'Текущий каталог снаружи песочницы — /home/opencode/workspace, а не /work. '
        'Не показывай ticket пользователю.\n[Задание пользователя]\n')

def submit(request):
    if not isinstance(request,dict) or set(request)!={'ticket','code','args','reason'}:
        raise ValueError('Invalid request fields')
    key=request['ticket']
    with CAPS_LOCK:
        cap=CAPS.get(key) if isinstance(key,str) else None
        if not cap or cap['used'] or cap['expires']<=time.monotonic():raise ValueError('Task ticket expired or already used')
        room=cap['room'];cap['used']=True
    if room not in allowed_rooms():raise ValueError('Room no longer allowed')
    code=request['code'];args=request['args'];reason=request['reason'];fingerprint=validate(code,args,reason)
    from approved_resume import bind_origin
    origin_token=room_context.set(room)
    try:
        origin=bind_origin(cap['origin'])
    finally:
        room_context.reset(origin_token)
    def action():
        with CAPS_LOCK:
            if CAPS.get(key) is not cap or cap['expires']<=time.monotonic():raise ValueError('Task ticket closed before submission')
        for path,data in records():
            if data.get('status')=='waiting' and data['expires']<=time.time():
                data['status']='expired';save(path,data)
            if data.get('room')==room and data.get('status') in ('creating','waiting','running','unknown'):
                raise ValueError('Room has a pending or uncertain request; use !python запросы / !python отмена')
        request_id=secrets.token_hex(16);path=FOLDER/(request_id+'.json')
        data={'id':request_id,'room':room,'actor':CONFIG['allowed_actor'],'status':'creating',
              'created':time.time(),'code':code,'args':args,'reason':reason,'digest':fingerprint,'message_id':None,'origin':origin}
        save(path,data)
        try:
            result=rpc('prepare',request_id,code=code,args=args)
            if result.get('status')!='prepared' or result.get('digest')!=fingerprint:raise ValueError('Preparation mismatch')
            data['expires']=result['expires'];save(path,data)
            material=code+json.dumps(args,ensure_ascii=True)+readable_reason(reason)
            fence='`'*max(3,1+max([len(run) for run in re.findall(r'`+',material)] or [0]))
            review=('СОГЛАСОВАНИЕ PYTHON '+request_id+'\n\n'
                '👍 — один запуск сохранённой копии; 👎 — отказ. До 10 минут.\n'
                'ВНЕ песочницы. Пользователь opencode, без sudo. Сеть и все доступные ему файлы, '
                'включая его конфигурацию и секреты, могут быть доступны коду.\n'
                'Каталог /home/opencode/workspace; чистое окружение; лимиты 30 с, 512 MiB, 64 задачи, '
                '32 MiB на файл, 32 KiB общего вывода. Изменения автоматически не откатываются.\n'
                'Импорты, другие файлы и внешний код не являются частью сохранённой копии.\n'
                'Причина (данные агента):\n'+fence+'\n'+readable_reason(reason)+'\n'+fence+'\n'
                'Аргументы:\n'+fence+'json\n'+json.dumps(args,ensure_ascii=True)+'\n'+fence+'\n'
                'Полный код:\n'+fence+'python\n'+code+'\n'+fence+'\n'
                'SHA-256 кода и аргументов: '+fingerprint+'\n'
                'Отмена: !python отмена или !стоп. Не согласовывай код, который не понимаешь.')
            data['message_id']=send_message(CONFIG,room,review,silent=True)
            if data['expires']<=time.time():raise ValueError('Request expired while publishing')
            data['status']='waiting';save(path,data)
            return {'status':'pending_approval','request_id':request_id,'digest':fingerprint,
                    'message':'No execution yet. Finish your response and await the user decision.'}
        except Exception:
            data['status']='unbound';save(path,data)
            try:rpc('cancel',request_id)
            except Exception:pass
            raise
    return locked(action)

class Intake(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10)
        _,uid,_=struct.unpack('3i',self.connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=pwd.getpwnam('opencode').pw_uid:return
        try:
            line=self.rfile.readline(32769)
            if len(line)>32768 or not line.endswith(b'\n'):raise ValueError('Invalid packet')
            result=submit(json.loads(line))
        except Exception as error:
            detail=str(error) if isinstance(error,(ValueError,SyntaxError)) else type(error).__name__
            result={'status':'error','message':detail}
            print('Approved Python intake:',type(error).__name__,flush=True)
        self.wfile.write(json.dumps(result,ensure_ascii=False).encode()+b'\n')
class Server(socketserver.ThreadingUnixStreamServer):daemon_threads=True

def start(config):
    global CONFIG
    CONFIG=config
    def recover():
        for path,data in records():
            if data.get('status')=='running':
                data['status']='unknown';save(path,data)
            elif data.get('status')=='creating':
                data['status']='unbound';save(path,data)
    locked(recover)
    path=Path(SOCKET)
    if path.exists() or path.is_symlink():
        info=path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid!=os.getuid():raise ValueError('Unsafe intake path')
        path.unlink()
    server=Server(SOCKET,Intake)
    os.chown(SOCKET,-1,pwd.getpwnam('opencode').pw_gid);os.chmod(SOCKET,0o660)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    print('Approved Python request intake ready',flush=True)
    return server

def send_result(send,request_id,result):
    content='Python '+request_id+':\n'+json.dumps(result,ensure_ascii=False)
    delivered=True
    for offset in range(0,len(content),1800):
        if send(content[offset:offset+1800]) is not True:
            delivered=False;break
    return delivered

def handle_command(event,send,config):
    command=text(event)
    closing=re.fullmatch(r'!python закрыть ([a-f0-9]{32})',command)
    if command not in ('!python запросы','!python отмена','!стоп') and not closing:return False
    if not authorized(event,config):return command!='!стоп'
    room=event['target']['id']
    if command=='!стоп':
        with CAPS_LOCK:
            for key in list(CAPS):
                if CAPS[key]['room']==room:del CAPS[key]
    def action():
        items=[(p,d) for p,d in records() if d.get('room')==room]
        if command=='!стоп':
            for path,data in items:
                continuation=data.get('continuation') or {}
                if isinstance(data.get('origin'),dict) and continuation.get('state')!='terminal_observed':
                    data['continuation_cancelled']=time.time();save(path,data)
        if closing:
            selected=[(p,d) for p,d in items if d['id']==closing.group(1)]
            if not selected:send('Запрос этой беседы не найден.');return True
            path,data=selected[0]
            if data['status'] not in ('unknown','unbound','expired'):
                send('Закрытие предусмотрено для неопределённых или непривязанных запросов.');return True
            result=rpc('status',data['id'])
            if result.get('status')=='running':
                send('Исполнитель ещё сообщает выполнение. Сначала !python отмена.');return True
            if result.get('status')=='prepared':rpc('cancel',data['id'])
            data['status']='closed_unknown';data['closed']=time.time();save(path,data)
            send('Запрос закрыт без повторного запуска. Это не отменяет уже выполненные действия.');return True
        if command=='!python запросы':
            if not items:send('Запросов системного Python в этой беседе нет.')
            for path,data in sorted(items,key=lambda item:item[1].get('created',0),reverse=True)[:3]:
                if data.get('status') in ('running','unknown'):
                    try:
                        result=rpc('status',data['id'])
                        if result.get('status') not in ('running','prepared','not_started'):
                            data['result']=result;data['status']=result['status'];save(path,data)
                    except Exception:pass
                if data.get('status')=='waiting' and data['expires']<=time.time():
                    data['status']='expired';save(path,data)
                if data.get('result'):send_result(send,data['id'],data['result'])
                else:send('Python '+data['id']+': '+data['status'])
            return True
        active=[(p,d) for p,d in items if d.get('status') in ('creating','waiting','running','unknown')]
        for path,data in active:
            try:result=rpc('cancel',data['id'])
            except Exception:result={'status':'unknown','message':'Cancellation not confirmed; do not retry'}
            if data['status'] in ('creating','waiting'):
                data['status']='cancelled';data['result']=result;save(path,data)
                send('Ожидающий запрос Python '+data['id']+' отменён. Запуск по этой реакции закрыт.')
            else:
                data['status']='unknown' if result.get('status') in ('prepared','not_started','running') else result.get('status','unknown')
                data['result']=result;save(path,data)
                send('Остановка Python '+data['id']+' запрошена. Проверь !python запросы; изменения не откатываются.')
        if command=='!стоп':
            from room_context import session_path
            from system_python_test import records as fixed_records
            normal_pending=json.loads(session_path().read_text()).get('pending')
            fixed_pending=any(d.get('room')==room and d.get('status') in ('waiting','running') for _,d in fixed_records())
            return bool(active) and not normal_pending and not fixed_pending
        if not active:send('Ожидающих или выполняющихся запросов Python нет.')
        return True
    try:return locked(action)
    except Exception as error:
        print('Approved Python command:',type(error).__name__,flush=True)
        send('Не удалось проверить состояние Python. Не повторяй запуск вслепую.')
        return command!='!стоп'

def handle_reaction(event,send,config):
    if not authorized(event,config) or event.get('type')!='Like':return False
    obj=event.get('object') or {};emoji=event.get('content')
    if obj.get('type')!='Note' or obj.get('name') not in ('message','',None) or not isinstance(emoji,str):return False
    emoji=emoji.replace('\ufe0f','')
    if emoji not in ('👍','👎'):return False
    room=event['target']['id'];mid=str(obj.get('id') or '')
    def decide():
        for path,data in records():
            if data.get('room')!=room or data.get('message_id')!=mid or data.get('actor')!=config['allowed_actor']:continue
            if data.get('status')!='waiting':return ('done',None,None)
            if data['expires']<=time.time():
                data['status']='expired';save(path,data);return ('expired',None,None)
            if emoji=='👎':
                data['status']='rejected';save(path,data)
                try:rpc('cancel',data['id'])
                except Exception:pass
                return ('rejected',None,None)
            import bridge,cancel_control
            from room_context import session_path
            if not bridge.busy.acquire(blocking=False):return ('busy',None,None)
            try:
                with cancel_control.lock:
                    if json.loads(session_path().read_text()).get('pending'):
                        bridge.busy.release();return ('busy',None,None)
                if digest(data['code'],data['args'])!=data['digest']:raise ValueError('Stored payload mismatch')
                status=rpc('status',data['id'])
                if status.get('status')!='prepared' or status.get('digest')!=data['digest']:
                    raise ValueError('Executor payload mismatch')
                data['status']='running';data['decided']=time.time();save(path,data)
            except BaseException:
                bridge.busy.release();raise
            return ('run',path,data)
        return (None,None,None)
    kind,path,data=locked(decide)
    if kind is None:return False
    if kind=='done':return True
    if kind=='expired':send('Запрос Python просрочен. Запуск не разрешён.');return True
    if kind=='rejected':send('Запрос Python отклонён. Код не запускался.');return True
    if kind=='busy':
        send('Согласие пока не принято: есть активное или незавершённое задание. '
             'После его завершения убери и заново поставь 👍.');return True
    import bridge
    resume_handoff={'lock_taken':False}
    try:
        try:
            result=rpc('execute',data['id'])
            if result.get('status')=='busy':
                rpc('cancel',data['id']);result={'status':'error','message':'Executor busy; approval consumed, no execution'}
        except Exception as error:result={'status':'unknown','message':type(error).__name__+'; no automatic retry'}
        def finish():
            stored=json.loads(path.read_text());stored['status']=result.get('status','unknown')
            stored['result']=result;save(path,stored)
        locked(finish)
        delivered=send_result(send,data['id'],result)
        def remember_delivery():
            stored=json.loads(path.read_text());stored['result_delivered']=delivered;save(path,stored)
        locked(remember_delivery)
        print('Approved Python result:',result.get('status','unknown'),flush=True)
        from approved_resume import run as continue_after_approval
        continue_after_approval(data['id'],send,resume_handoff)
    finally:
        if not resume_handoff['lock_taken']:bridge.busy.release()
    return True

def readable_reason(reason):
    import unicodedata
    visible=''.join((chr(92)+'u'+format(ord(c),'04x')) if unicodedata.category(c) in ('Cf','Cs','Zl','Zp') else c for c in reason)
    return json.dumps(visible,ensure_ascii=False)

