"""Approval transport test only: this module never executes submitted code."""
import fcntl,hashlib,hmac,json,os,re,secrets,threading,time,urllib.request
from pathlib import Path
from room_context import allowed_rooms

FOLDER=Path.home()/'.config/talk-opencode/approval-probe'
thread_lock=threading.RLock()

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def text(event):
    value=(event.get('object') or {}).get('content','')
    if isinstance(value,str):
        try:parsed=json.loads(value)
        except ValueError:return value.strip()
        if isinstance(parsed,dict):value=parsed.get('message','')
    elif isinstance(value,dict):value=value.get('message','')
    return value.strip() if isinstance(value,str) else ''


def authorized(event,config):
    return ((event.get('actor') or {}).get('id')==config['allowed_actor']
            and (event.get('actor') or {}).get('type')=='Person'
            and (event.get('target') or {}).get('id') in allowed_rooms())


def save(path,data):
    temporary=FOLDER/('.tmp-'+secrets.token_hex(12))
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'w') as stream:json.dump(data,stream,ensure_ascii=False)
        os.replace(temporary,path)
    finally:temporary.unlink(missing_ok=True)


def find_sent_message(messages, room, message, reference):
    if not isinstance(messages,list):
        raise ValueError('Invalid chat history response')
    matches=[]
    for item in messages:
        if not isinstance(item,dict):continue
        if (item.get('actorType')!='bots' or str(item.get('actorId'))!='bot-b4204a3f24d21eb4afaa09489f24b740a1076a74'
            or item.get('token')!=room or item.get('message')!=message
            or item.get('systemMessage','') or item.get('messageType','comment')!='comment'):
            continue
        # Some servers omit referenceId. Exact message includes an unpredictable probe ID.
        received_reference=item.get('referenceId')
        if received_reference not in (None,'',reference):continue
        mid=str(item.get('id',''))
        if re.fullmatch(r'[0-9]{1,20}',mid):matches.append(mid)
    if len(matches)>1:raise ValueError('Ambiguous bot message lookup')
    return matches[0] if matches else None


def send_message(config,room,message,silent=False):
    import base64
    from urllib.parse import quote,urlencode,urlsplit
    base=config['nextcloud_url'].rstrip('/')
    if urlsplit(base).scheme!='https':raise ValueError('HTTPS required')
    creds=json.loads((Path.home()/'.config/talk-nextcloud/credentials.json').read_text())
    if not isinstance(creds.get('username'),str) or not isinstance(creds.get('app_password'),str):
        raise ValueError('Invalid Nextcloud credential format')
    if not creds['username'] or not creds['app_password']:raise ValueError('Empty Nextcloud credentials')
    auth=base64.b64encode((creds['username']+':'+creds['app_password']).encode()).decode()
    reference=secrets.token_hex(32)
    random=secrets.token_hex(32)
    signature=hmac.new(config['bot_secret'].encode(),(random+message).encode(),hashlib.sha256).hexdigest()
    request=urllib.request.Request(base+'/ocs/v2.php/apps/spreed/api/v1/bot/'+quote(room,safe='')+'/message',
        data=json.dumps({'message':message,'referenceId':reference,'silent':bool(silent)}).encode(),
        headers={'Content-Type':'application/json','Accept':'application/json','OCS-APIRequest':'true',
                 'X-Nextcloud-Talk-Bot-Random':random,'X-Nextcloud-Talk-Bot-Signature':signature})
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    with opener.open(request,timeout=15) as response:
        if response.status!=201:raise ValueError('Unexpected message status')
        response.read(2_000_000)
    # Never repeat POST. Only read history to find the message just sent.
    query=urlencode({'lookIntoFuture':0,'limit':200,'setReadMarker':0,
                     'noStatusUpdate':1,'markNotificationsAsRead':0})
    for attempt in range(3):
        request=urllib.request.Request(base+'/ocs/v2.php/apps/spreed/api/v1/chat/'+quote(room,safe='')+'?'+query,
            headers={'Authorization':'Basic '+auth,'Accept':'application/json','OCS-APIRequest':'true'})
        with opener.open(request,timeout=10) as response:
            envelope=json.loads(response.read(4_000_000)).get('ocs') or {}
        meta=envelope.get('meta') or {}
        if meta.get('status')!='ok' and meta.get('statuscode') not in (100,200):
            raise ValueError('Unsuccessful history response')
        mid=find_sent_message(envelope.get('data'),room,message,reference)
        if mid:
            print('Approval probe: message ID verified in chat history',flush=True)
            return mid
        if attempt<2:time.sleep(0.4)
    print('Approval probe: no uniquely verified message from configured bot actor in latest 200 messages',flush=True)
    raise ValueError('Verified bot message not found')


def records():
    for path in FOLDER.glob('probe-*.json'):
        if not re.fullmatch(r'probe-[a-f0-9]{24}\.json',path.name) or path.is_symlink():continue
        yield path,json.loads(path.read_text())


def locked(action):
    with thread_lock:
        fd=os.open(FOLDER/'.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'a') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX)
            return action()


def handle_command(event,send,config):
    command=text(event)
    if command not in ('!python тест','!python тест-отмена'):return False
    if not authorized(event,config):return True
    room=event['target']['id']
    def action():
        now=time.time();active=[]
        for path,data in records():
            if data.get('status')=='waiting' and data.get('expires',0)<=now:
                data['status']='expired';save(path,data)
            if data.get('room')==room and data.get('status')=='waiting':active.append((path,data))
        if command=='!python тест-отмена':
            for path,data in active:
                data['status']='cancelled';save(path,data)
            send('Тестовые запросы этой беседы отменены.' if active else 'Ожидающих тестовых запросов нет.')
            return
        if active:
            send('Тестовый запрос уже ожидает реакцию. Согласуй, отклони или напиши !python тест-отмена.')
            return
        token=secrets.token_hex(12);path=FOLDER/('probe-'+token+'.json')
        data={'id':token,'room':room,'actor':config['allowed_actor'],'status':'creating',
              'created':now,'expires':now+300,'message_id':None}
        save(path,data)
        message=('ТЕСТ СОГЛАСОВАНИЯ '+token+'\n\n'
                 'Это проверка реакций. Никакой код не запустится.\n'
                 '👍 — согласовать тест; 👎 — отклонить тест.\n'
                 'Поставь реакцию именно на это сообщение. Запрос действует 5 минут.\n'
                 'Отмена: !python тест-отмена')
        try:
            data['message_id']=send_message(config,room,message)
            data['status']='waiting';data['expires']=time.time()+300;save(path,data)
        except Exception as error:
            data['status']='unbound';save(path,data)
            print('Approval probe create:',type(error).__name__,flush=True)
            send('Не удалось привязать тест к ID сообщения. Реакции ничего не разрешат. '
                 'Не повторяй запрос вслепую; проверь журнал approval probe.')
    locked(action)
    return True


def handle_reaction(event,send,config):
    if not authorized(event,config):return
    # Removing a reaction never approves or reverses a terminal decision.
    if event.get('type')!='Like':return
    obj=event.get('object') or {}
    if obj.get('type')!='Note' or obj.get('name') not in ('message','',None):return
    mid=str(obj.get('id') or '')
    emoji=event.get('content')
    if not isinstance(emoji,str):return
    emoji=emoji.replace('\ufe0f','')
    if emoji not in ('👍','👎'):return
    room=event['target']['id']
    def action():
        for path,data in records():
            if (data.get('room')!=room or data.get('message_id')!=mid
                or data.get('actor')!=config['allowed_actor'] or data.get('status')!='waiting'):continue
            if data['expires']<=time.time():
                data['status']='expired';save(path,data)
                send('Срок тестового запроса истёк. Ничего не выполнено.')
                return
            data['status']='approved_test' if emoji=='👍' else 'rejected_test'
            data['decided']=time.time();save(path,data)
            print('Approval probe:',data['status'],flush=True)
            send('Тест: согласование принято. Системный Python не запускался.' if emoji=='👍'
                 else 'Тест: запрос отклонён. Системный Python не запускался.')
            return
    locked(action)
