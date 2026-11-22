"""Real approval of a fixed system Python identity test only."""
import fcntl,hashlib,json,os,re,secrets,socket,threading,time
from pathlib import Path
from approval_probe import authorized,text,send_message
FOLDER=Path.home()/'.config/talk-opencode/system-python-test'
SOCKET='/run/talk-python-executor/control.sock'
TEST_CODE="import json, os, pwd\nprint(json.dumps({'user': pwd.getpwuid(os.getuid()).pw_name, 'uid': os.getuid(), 'euid': os.geteuid(), 'cwd': os.getcwd(), 'result': sum(i*i for i in range(1,11))}, ensure_ascii=False))\n"
LOCK=threading.RLock()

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
def rpc(action,key=None):
    payload={'action':action}
    if key is not None:payload['id']=key
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
        client.settimeout(48);client.connect(SOCKET)
        client.sendall(json.dumps(payload).encode()+b'\n')
        with client.makefile('rb') as stream:line=stream.readline(32769)
    if len(line)>32768 or not line.endswith(b'\n'):raise ValueError('Invalid executor receipt')
    result=json.loads(line)
    if not isinstance(result,dict):raise ValueError('Invalid executor result')
    return result

def handle_command(event,send,config):
    command=text(event)
    commands=('!python системный-тест','!python системный-статус','!python системный-отмена','!стоп')
    if command not in commands:return False
    if not authorized(event,config):return command!='!стоп'
    room=event['target']['id']
    def action():
        now=time.time();active=[];all_records=[]
        for path,data in records():
            if data.get('room')!=room:continue
            if data.get('status')=='waiting' and data['expires']<=now:
                data['status']='expired';save(path,data)
            all_records.append((path,data))
            if data.get('status') in ('waiting','running'):active.append((path,data))
        if command in ('!стоп','!python системный-отмена'):
            if not active:
                if command!='!стоп':send('Ожидающего или выполняющегося системного теста нет.')
                return command!='!стоп'
            for path,data in active:
                if data['status']=='waiting':data['status']='cancelled';save(path,data)
                else:
                    try:rpc('cancel',data['id'])
                    except Exception:pass
                    send('Остановка системного теста запрошена; итог проверяется отдельно.')
            if any(data['status']=='cancelled' for _,data in active):send('Ожидающий системный тест отменён.')
            # Preserve cancellation of an independent active OpenCode task.
            from room_context import session_path
            state=json.loads(session_path().read_text())
            return not state.get('pending') if command=='!стоп' else True
        if command=='!python системный-статус':
            recent=sorted(all_records,key=lambda pair:pair[1].get('created',0),reverse=True)[:3]
            if not recent:send('Системных тестов в этой беседе ещё нет.')
            for path,data in recent:
                if data['status'] in ('running','unknown'):
                    try:
                        result=rpc('status',data['id'])
                        if result.get('status') not in ('running','not_started'):
                            data['status']=result['status'];data['result']=result;save(path,data)
                    except Exception:pass
                send('Системный тест '+data['id']+': '+data['status']+
                     ('\n'+json.dumps(data['result'],ensure_ascii=False) if data.get('result') else ''))
            return True
        if active:
            send('Системный тест уже ожидает решения или выполняется. Новый не создан.');return True
        receipt=rpc('ping')
        digest=hashlib.sha256(TEST_CODE.encode()).hexdigest()
        if receipt.get('mode') not in ('fixed-test-only','approved-scripts-v1') or receipt.get('sha256')!=digest:
            raise ValueError('Executor fixed script mismatch')
        key=secrets.token_hex(16);path=FOLDER/(key+'.json')
        data={'id':key,'room':room,'actor':config['allowed_actor'],'status':'creating',
              'created':now,'expires':now+600,'message_id':None,'sha256':digest}
        save(path,data)
        message=('РЕАЛЬНЫЙ СИСТЕМНЫЙ ТЕСТ '+key+'\n\n'
                 '👍 разрешает один запуск следующего фиксированного кода вне Bubblewrap.\n'
                 '👎 отклоняет. Срок — 10 минут.\n'
                 'Пользователь: opencode, без sudo. Сеть и файлы доступны по его правам, '
                 'но этот тест не обращается в сеть и не записывает файлы.\n'
                 'Каталог: /home/opencode/workspace. Лимиты: 30 с, 512 MiB, 64 задачи.\n'
                 'Код (фиксирован исполнителем):\n```python\n'+TEST_CODE+'```\n'
                 'SHA-256: '+digest+'\n'
                 'Отмена: !python системный-отмена или !стоп')
        try:
            data['message_id']=send_message(config,room,message)
            data['status']='waiting';data['expires']=time.time()+600;save(path,data)
        except Exception:
            data['status']='unbound';save(path,data)
            raise
        return True
    try:return locked(action)
    except Exception as error:
        print('System Python test command:',type(error).__name__,flush=True)
        send('Не удалось обработать системный тест. Код не запускается без привязанного согласования. '
             'Проверь журнал; не повторяй вслепую.')
        return True

def handle_reaction(event,send,config):
    if not authorized(event,config) or event.get('type')!='Like':return False
    obj=event.get('object') or {};emoji=event.get('content')
    if obj.get('type')!='Note' or obj.get('name') not in ('message','',None) or not isinstance(emoji,str):return False
    emoji=emoji.replace('\ufe0f','')
    if emoji not in ('👍','👎'):return False
    room=event['target']['id'];mid=str(obj.get('id') or '')
    def action():
        for path,data in records():
            if data.get('room')!=room or data.get('message_id')!=mid or data.get('actor')!=config['allowed_actor']:continue
            if data.get('status')!='waiting':return ('done',None,None)
            if data['expires']<=time.time():
                data['status']='expired';save(path,data);return ('expired',None,None)
            if emoji=='👎':
                data['status']='rejected';save(path,data);return ('rejected',None,None)
            # Do not overlap execution with a live OpenCode task or its pending recovery.
            import bridge,cancel_control
            from room_context import session_path
            if not bridge.busy.acquire(blocking=False):return ('busy',None,None)
            try:
                with cancel_control.lock:
                    if json.loads(session_path().read_text()).get('pending'):
                        bridge.busy.release();return ('busy',None,None)
                data['status']='running';data['decided']=time.time();save(path,data)
            except BaseException:
                bridge.busy.release();raise
            return ('run',path,data)
        return (None,None,None)
    kind,path,data=locked(action)
    if kind is None:return False
    if kind=='done':return True
    if kind=='expired':send('Срок системного теста истёк. Код не запускался.');return True
    if kind=='rejected':send('Системный тест отклонён. Код не запускался.');return True
    if kind=='busy':
        send('Согласие пока не принято: есть активное или незавершённое задание. '
             'После его завершения убери и заново поставь 👍.');return True
    import bridge
    try:
        try:result=rpc('execute',data['id'])
        except Exception as error:result={'status':'unknown','message':type(error).__name__+'; no automatic retry'}
        def finish():
            stored=json.loads(path.read_text());stored['status']=result.get('status','unknown')
            stored['result']=result;save(path,stored)
        locked(finish)
        send('Системный тест '+data['id']+' завершён:\n'+json.dumps(result,ensure_ascii=False))
        print('System Python approved test:',result.get('status','unknown'),flush=True)
    finally:bridge.busy.release()
    return True

def recover():
    def action():
        for path,data in records():
            if data.get('status')=='running':
                data['status']='unknown'
                data['recovery_note']='Bridge restarted; no automatic retry'
                save(path,data)
    locked(action)

