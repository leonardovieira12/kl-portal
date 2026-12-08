import base64, hashlib, hmac, io, json, os, re, secrets, sys, tempfile, threading, time, zipfile
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse, parse_qs, urlencode, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError

CID=os.environ.get('GOOGLE_CLIENT_ID','')
SECRET=os.environ.get('GOOGLE_CLIENT_SECRET','')
ORIGIN='https://kl-portal.onrender.com'
REDIRECT=os.environ.get('GOOGLE_REDIRECT_URI',ORIGIN+'/auth/google/callback')
DRIVE='https://www.googleapis.com/auth/drive.readonly'
TOKEN='https://oauth2.googleapis.com/token'
ROOT=Path(__file__).resolve().parent/'public'
TTL=7200
MAX_ZIP=100*1024*1024
MAX_IMAGE=8*1024*1024
MAX_TOTAL=40*1024*1024
MAX_PHOTOS=500
SESSIONS={}
PENDING={}
LOCK=threading.RLock()
WORKER=threading.Semaphore(1)

def now(): return time.time()
def iso(): return datetime.now(timezone.utc).isoformat()
def random(): return secrets.token_urlsafe(32)
def equal(a,b): return isinstance(a,str) and isinstance(b,str) and hmac.compare_digest(a,b)
def cookie(k,v,age):
    return f'{k}={v}; Path=/; Max-Age={age}; Secure; HttpOnly; SameSite=Lax'
def google_json(url,token=None,form=None):
    headers={'Accept':'application/json'}
    if token: headers['Authorization']='Bearer '+token
    data=None
    if form is not None:
        data=urlencode(form).encode();headers['Content-Type']='application/x-www-form-urlencoded'
    with urlopen(Request(url,headers=headers,data=data),timeout=25) as r:
        return json.loads(r.read(2*1024*1024))
def access(s):
    if s.get('access') and s.get('token_until',0)>now()+60:return s['access']
    if not s.get('refresh'):raise ValueError('Reconecte o Google Drive para renovar a autorização.')
    t=google_json(TOKEN,form={'client_id':CID,'client_secret':SECRET,'grant_type':'refresh_token','refresh_token':s['refresh']})
    s['access']=t['access_token'];s['token_until']=now()+int(t.get('expires_in',3600))
    return s['access']
def list_drive(s,q):
    token=access(s);out=[];page=''
    for _ in range(10):
        params={'q':q,'fields':'nextPageToken,files(id,name,size,mimeType,modifiedTime)','pageSize':100}
        if page:params['pageToken']=page
        result=google_json('https://www.googleapis.com/drive/v3/files?'+urlencode(params),token)
        out.extend(result.get('files',[]));page=result.get('nextPageToken','')
        if not page:break
    return out
def raster(data):
    if data.startswith(b'\xff\xd8\xff'):return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):return 'image/png'
    if data[:6] in (b'GIF87a',b'GIF89a'):return 'image/gif'
    if data[:4]==b'RIFF' and data[8:12]==b'WEBP':return 'image/webp'
    return None
def is_photo_path(name):
    p=PurePosixPath(name)
    return not p.is_absolute() and '..' not in p.parts and any(part.casefold() in ('google photos','google fotos') for part in p.parts[:-1])
def import_zip(s,stream):
    added=dup=skip=0
    with zipfile.ZipFile(stream) as z:
        infos=z.infolist()
        if len(infos)>25000:raise ValueError('ZIP excede o limite de entradas.')
        lookup={i.filename:i for i in infos}
        for item in infos:
            if item.is_dir() or not is_photo_path(item.filename):continue
            if PurePosixPath(item.filename).suffix.lower() not in ('.jpg','.jpeg','.png','.gif','.webp'):continue
            if item.file_size>MAX_IMAGE or item.file_size<8 or item.flag_bits&1 or item.file_size>max(1,item.compress_size)*300:
                skip+=1;continue
            if len(s['photos'])>=MAX_PHOTOS or s['bytes']+item.file_size>MAX_TOTAL:
                skip+=1;continue
            with z.open(item) as f:data=f.read(MAX_IMAGE+1)
            mime=raster(data)
            if not mime or len(data)>MAX_IMAGE:skip+=1;continue
            digest=hashlib.sha256(data).hexdigest()
            if digest in s['photos']:dup+=1;continue
            p=PurePosixPath(item.filename);taken=''
            for side in (item.filename+'.supplemental-metadata.json',item.filename+'.json'):
                meta=lookup.get(side)
                if meta and meta.file_size<65536:
                    try:
                        t=json.loads(z.read(meta)).get('photoTakenTime',{}).get('timestamp')
                        if t:taken=datetime.fromtimestamp(int(t),timezone.utc).isoformat()
                    except (ValueError,TypeError,OverflowError,KeyError,AttributeError):pass
                    if taken:break
            with LOCK:
                s['photos'][digest]={'id':digest,'name':p.name,'album':p.parent.name,'taken':taken,'data':data,'mime':mime}
                s['bytes']+=len(data)
            added+=1
    return added,dup,skip
def clean():
    with LOCK:
        for k in list(PENDING):
            if PENDING[k]['until']<now():PENDING.pop(k,None)
        for k in list(SESSIONS):
            if SESSIONS[k]['until']<now() and not SESSIONS[k].get('busy'):SESSIONS.pop(k,None)
def drive_diagnostic(e):
    # Only report recognized machine-readable reasons. Do not log Google's raw response.
    reasons=set()
    try:
        payload=json.loads(e.read(65536))
        err=payload.get('error',{})
        if isinstance(err,dict):
            for item in err.get('errors',[])+err.get('details',[]):
                if isinstance(item,dict) and isinstance(item.get('reason'),str):
                    reasons.add(item['reason'])
            if isinstance(err.get('status'),str):reasons.add(err['status'])
        elif isinstance(err,str):reasons.add(err)
    except Exception:pass
    options=[
        (('SERVICE_DISABLED','accessNotConfigured','serviceDisabled'),'SERVICE_DISABLED','Ative a Google Drive API no mesmo projeto das credenciais OAuth (144677263810).'),
        (('ACCESS_TOKEN_SCOPE_INSUFFICIENT','insufficientPermissions'),'ACCESS_TOKEN_SCOPE_INSUFFICIENT','Reconecte o Drive e permita o acesso de leitura solicitado.'),
        (('domainPolicy','ORG_RESTRICTION_VIOLATION','ACCESS_BLOCKED_BY_ADMIN'),'domainPolicy','Uma politica da conta ou organizacao bloqueia o acesso ao Drive.'),
        (('insufficientFilePermissions','appNotAuthorizedToFile','fileNotDownloadable','cannotDownloadFile'),'filePermission','Verifique se a conta tem permissao de leitura e download do arquivo.'),
        (('rateLimitExceeded','userRateLimitExceeded','RATE_LIMIT_EXCEEDED','dailyLimitExceeded','quotaExceeded','RESOURCE_EXHAUSTED'),'rateLimitExceeded','Limite do Google atingido; tente novamente mais tarde.'),
        (('invalid_grant','authError','UNAUTHENTICATED'),'authError','Reconecte a conta Google para obter nova autorizacao.'),
        (('BILLING_DISABLED','billingNotEnabled'),'BILLING_DISABLED','Verifique o estado do projeto no Google Cloud; nao contrate nada para este teste.'),
        (('CONSUMER_INVALID','PROJECT_INVALID','CONSUMER_SUSPENDED'),'projectRestriction','Verifique o estado e a configuracao do projeto Google Cloud.')
    ]
    for keys,code,hint in options:
        if reasons.intersection(keys):return code,hint
    return 'PERMISSION_DENIED' if e.code==403 else 'HTTP_ERROR','Verifique a API, as permissoes e o projeto; o Google nao informou um motivo reconhecido.'

def run_sync(s):
    if not WORKER.acquire(blocking=False):
        with LOCK:s['busy']=False;s['status']='Servidor ocupado; tente novamente.'
        return
    phase='consulta de pastas'
    try:
        if not s.get('folder'):
            fs=list_drive(s,"trashed = false and mimeType = 'application/vnd.google-apps.folder' and name = 'Takeout'")
            if len(fs)==1:s['folder']=fs[0]['id']
            else:raise ValueError('Configure o link ou ID da pasta Takeout.')
        folder=s['folder']
        phase='listagem de arquivos'
        files=list_drive(s,"trashed = false and '"+folder+"' in parents and (mimeType = 'application/zip' or name contains '.zip')")
        found=0;count=0
        for f in files:
            if not re.fullmatch(r'takeout.*\.zip',f['name'],re.I):continue
            found+=1;fid=f['id']
            if fid in s['processed']:continue
            if count>=3:break
            count+=1
            if int(f.get('size') or 0)>MAX_ZIP:
                with LOCK:
                    s['imports'].insert(0,{'name':f['name']+' (acima de 100 MiB)','created':iso(),'added':0,'duplicates':0,'skipped':1});s['processed'].add(fid)
                continue
            phase='download do ZIP'
            token=access(s)
            with tempfile.TemporaryFile() as dest:
                with urlopen(Request('https://www.googleapis.com/drive/v3/files/'+quote(fid,safe='')+'?alt=media',headers={'Authorization':'Bearer '+token}),timeout=45) as response:
                    size=0
                    while True:
                        chunk=response.read(65536)
                        if not chunk:break
                        size+=len(chunk)
                        if size>MAX_ZIP:raise ValueError('ZIP excede 100 MiB; use uma exportação menor para teste.')
                        dest.write(chunk)
                dest.seek(0)
                a,d,b=import_zip(s,dest)
            with LOCK:
                s['processed'].add(fid);s['imports'].insert(0,{'name':f['name'],'created':iso(),'added':a,'duplicates':d,'skipped':b})
        with LOCK:s['status']=f'Verificação concluída: {found} ZIP(s) encontrados; {len(s["photos"])} fotos no acervo.'
    except HTTPError as e:
        code,hint=drive_diagnostic(e)
        print(f'FamilyFlow Drive diagnostic: HTTP {e.code} | {phase} | {code}',flush=True)
        with LOCK:s['status']=f'Google Drive HTTP {e.code} [{code}] — {phase}. {hint}'
    except (ValueError,zipfile.BadZipFile) as e:
        with LOCK:s['status']=str(e)[:180]
    except Exception:
        with LOCK:s['status']='Falha temporária na importação. Tente novamente.'
    finally:
        with LOCK:s['last_sync']=iso();s['busy']=False;s['imports']=s['imports'][:30]
        WORKER.release()
def start_sync(s,force=False):
    with LOCK:
        if not s.get('drive') or s.get('busy') or (not force and now()-s.get('attempt',0)<300):return
        s['busy']=True;s['attempt']=now();s['status']='Buscando exportações no Drive…'
        threading.Thread(target=run_sync,args=(s,),daemon=True).start()
def tick():
    while True:
        time.sleep(60);clean()
        with LOCK:active=list(SESSIONS.values())
        for s in active:
            if s.get('until',0)>now() and s.get('folder'):start_sync(s)

class Handler(SimpleHTTPRequestHandler):
    def __init__(self,*a,**kw):super().__init__(*a,directory=str(ROOT),**kw)
    def log_message(self,fmt,*a):
        # OAuth codes, cookies and URLs containing credentials must not appear in logs.
        pass
    def end_headers(self):
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Frame-Options','DENY')
        super().end_headers()
    def list_directory(self,p):self.send_error(404)
    def guess_type(self,p):return 'application/manifest+json' if p.endswith('.webmanifest') else super().guess_type(p)
    def cookies(self):
        c=SimpleCookie()
        try:c.load(self.headers.get('Cookie',''))
        except Exception:pass
        return {k:v.value for k,v in c.items()}
    def session(self):
        sid=self.cookies().get('ff_session','')
        with LOCK:
            s=SESSIONS.get(sid)
            return (sid,s) if s and s['until']>now() else ('',None)
    def send_data(self,status,data,kind='application/json',cookies=()):
        if kind=='application/json':data=json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(data)))
        for c in cookies:self.send_header('Set-Cookie',c)
        self.end_headers()
        try:self.wfile.write(data)
        except (BrokenPipeError,ConnectionResetError):pass
    def error(self,status,msg):self.send_data(status,{'detail':msg})
    def redirect(self,url,cookies=()):
        self.send_response(303);self.send_header('Location',url)
        for c in cookies:self.send_header('Set-Cookie',c)
        self.end_headers()
    def state(self,s):
        if not s:return {'google_configured':bool(CID and SECRET),'demo_enabled':False,'user':None}
        with LOCK:
            f={'id':'private','name':'Meu acervo temporário','invite':''}
            return {'google_configured':True,'demo_enabled':False,'user':s['user'],'csrf':s['csrf'],'family':f,'families':[f],
              'photos':[{k:v for k,v in p.items() if k not in ('data','mime')} for p in s['photos'].values()],
              'members':[{'name':s['user']['name']}],'imports':s['imports'][:30],
              'connection':{'folder':s.get('folder',''),'status':s.get('status','Conectado'),'last_sync':s.get('last_sync')} if s.get('drive') else None}
    def auth_start(self,q):
        if not CID or not SECRET:return self.error(503,'Configure as credenciais Google no Render.')
        sid,s=self.session();mode=q.get('mode',['login'])[0]
        if mode=='drive' and not s:return self.redirect('/')
        clean();state=random();verifier=random()
        with LOCK:
            if len(PENDING)>=100:return self.error(429,'Muitas autenticações. Tente novamente.')
            PENDING[state]={'until':now()+600,'mode':mode,'sid':sid,'verifier':verifier}
        challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
        params={'client_id':CID,'redirect_uri':REDIRECT,'response_type':'code','scope':'openid email profile'+(' '+DRIVE if mode=='drive' else ''),'state':state,'code_challenge':challenge,'code_challenge_method':'S256','prompt':'consent' if mode=='drive' else 'select_account'}
        if mode=='drive':params.update({'access_type':'offline','login_hint':s['user']['email']})
        self.redirect('https://accounts.google.com/o/oauth2/v2/auth?'+urlencode(params),[cookie('ff_oauth',state,600)])
    def callback(self,q):
        state=q.get('state',[''])[0];current=self.cookies().get('ff_oauth','')
        if not state or not equal(state,current):return self.redirect('/?oauth=state')
        with LOCK:p=PENDING.pop(state,None)
        if not p or p['until']<now() or 'error' in q or not q.get('code'):return self.redirect('/?oauth=denied',[cookie('ff_oauth','',0)])
        try:
            t=google_json(TOKEN,form={'code':q['code'][0],'client_id':CID,'client_secret':SECRET,'redirect_uri':REDIRECT,'grant_type':'authorization_code','code_verifier':p['verifier']})
            info=google_json('https://openidconnect.googleapis.com/v1/userinfo',t['access_token'])
            if not info.get('sub') or not info.get('email') or not info.get('email_verified'):raise ValueError('Invalid identity')
            sid,s=self.session()
            if p['mode']=='drive':
                if not s or not equal(sid,p['sid']) or s['sub']!=info['sub'] or DRIVE not in t.get('scope','').split():raise ValueError('Drive identity or permission mismatch')
                with LOCK:
                    s.update({'drive':True,'access':t['access_token'],'refresh':t.get('refresh_token') or s.get('refresh'),'token_until':now()+int(t.get('expires_in',3600)),'status':'Drive autorizado; procurando pasta Takeout.'})
                start_sync(s,True)
            else:
                clean()
                with LOCK:
                    if len(SESSIONS)>=4 and sid not in SESSIONS:raise ValueError('Session capacity')
                    if sid in SESSIONS and SESSIONS[sid].get('busy'):raise ValueError('Import in progress')
                    SESSIONS.pop(sid,None)
                    sid=random();s={'sub':info['sub'],'user':{'name':info.get('name') or info['email'],'email':info['email']},'csrf':random(),'until':now()+TTL,'photos':{},'imports':[],'processed':set(),'bytes':0,'drive':False,'busy':False}
                    SESSIONS[sid]=s
            self.redirect('/',[cookie('ff_session',sid,int(s['until']-now())),cookie('ff_oauth','',0)])
        except Exception:self.redirect('/?oauth=failed',[cookie('ff_oauth','',0)])
    def do_GET(self):
        u=urlparse(self.path);path=u.path;q=parse_qs(u.query)
        if path=='/healthz':return self.send_data(200,{'ok':True,'app':'FamilyFlow','mode':'google-test','google_configured':bool(CID and SECRET)})
        if path=='/auth/google':return self.auth_start(q)
        if path=='/auth/google/callback':return self.callback(q)
        sid,s=self.session()
        if path=='/api/state':return self.send_data(200,self.state(s))
        if path.startswith('/media/'):
            with LOCK:p=s['photos'].get(path.removeprefix('/media/')) if s else None
            if not p:return self.error(404,'Imagem não encontrada.')
            return self.send_data(200,p['data'],p['mime'])
        if path.startswith('/api/') or path.startswith('/auth/'):return self.error(404,'Rota não encontrada.')
        if path not in ('/','/index.html','/manifest.webmanifest','/sw.js','/icon-192.png','/icon-512.png'):return self.send_error(404)
        super().do_GET()
    def do_POST(self):
        sid,s=self.session()
        if not s:return self.error(401,'Faça login novamente.')
        if not equal(self.headers.get('X-CSRF-Token',''),s['csrf']) or self.headers.get('Origin')!=ORIGIN:return self.error(403,'Requisição não autorizada.')
        path=urlparse(self.path).path
        try:
            n=int(self.headers.get('Content-Length','0'))
            if n<0 or n>4096:return self.error(413,'Requisição grande demais.')
            data=json.loads(self.rfile.read(n) or b'{}')
            if not isinstance(data,dict):raise ValueError()
        except (ValueError,TypeError):return self.error(400,'Dados inválidos.')
        if path=='/api/logout':
            with LOCK:
                if s.get('busy'):return self.error(409,'Aguarde a importação terminar.')
                SESSIONS.pop(sid,None)
            return self.send_data(200,{},cookies=[cookie('ff_session','',0)])
        if path in ('/api/folder','/api/sync','/api/disconnect'):
            if not s.get('drive'):return self.error(400,'Conecte o Google Drive.')
            with LOCK:
                if s.get('busy') and path!='/api/sync':return self.error(409,'Aguarde a importação terminar.')
                if path=='/api/disconnect':
                    for k in ('access','refresh','token_until','folder'):s.pop(k,None)
                    s.update({'drive':False,'photos':{},'processed':set(),'imports':[],'bytes':0})
                elif path=='/api/folder':
                    v=str(data.get('folder','')).strip();m=re.search(r'/folders/([A-Za-z0-9_-]+)',v)
                    folder=m.group(1) if m else v
                    if not re.fullmatch(r'[A-Za-z0-9_-]{10,150}',folder):return self.error(400,'Informe o ID ou link válido da pasta.')
                    s['folder']=folder;s['status']='Pasta configurada.'
            if path!='/api/disconnect':start_sync(s,True)
            return self.send_data(200,{})
        return self.error(400,'Recurso não ativado nesta versão de teste.')

def selftest():
    s={'photos':{},'bytes':0}
    b=io.BytesIO()
    with zipfile.ZipFile(b,'w') as z:
        z.writestr('Takeout/Google Photos/2026/photo.jpg',b'\xff\xd8\xff'+b'example123')
        z.writestr('Takeout/Google Photos/2026/photo.jpg.json',json.dumps({'photoTakenTime':{'timestamp':'1700000000'}}))
        z.writestr('Takeout/Other/private.jpg',b'\xff\xd8\xff'+b'private')
        z.writestr('Takeout/Google Photos/2026/duplicate.jpg',b'\xff\xd8\xff'+b'example123')
    b.seek(0)
    assert import_zip(s,b)==(1,1,0)
    assert len(s['photos'])==1 and next(iter(s['photos'].values()))['taken'].startswith('2023')
    assert not is_photo_path('../Google Photos/test.jpg')
    for reason,expected in [('SERVICE_DISABLED','SERVICE_DISABLED'),('ACCESS_TOKEN_SCOPE_INSUFFICIENT','ACCESS_TOKEN_SCOPE_INSUFFICIENT'),('rateLimitExceeded','rateLimitExceeded'),('unknown','PERMISSION_DENIED')]:
        body=io.BytesIO(json.dumps({'error':{'details':[{'reason':reason}],'message':'private raw response'}}).encode())
        e=HTTPError('https://www.googleapis.com/drive/v3/files',403,'Forbidden',{},body)
        code,hint=drive_diagnostic(e)
        assert code==expected and 'private raw response' not in hint
    print('FamilyFlow offline ZIP and Drive diagnostics tests passed',flush=True)

if __name__=='__main__':
    if '--selftest' in sys.argv:selftest()
    else:
        threading.Thread(target=tick,daemon=True).start()
        print('FamilyFlow Google test server ready',flush=True)
        ThreadingHTTPServer(('0.0.0.0',int(os.environ.get('PORT','10000'))),Handler).serve_forever()
