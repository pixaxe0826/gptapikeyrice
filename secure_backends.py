"""macOS Keychain and account-private Linux encryption; no plaintext fallback."""
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from provider import APIError

def private_write(path,data):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    descriptor,temp=tempfile.mkstemp(dir=path.parent)
    try:
        if os.name!='nt':os.fchmod(descriptor,0o600)
        with os.fdopen(descriptor,'wb') as stream:stream.write(data);stream.flush();os.fsync(stream.fileno())
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)

class MacKeychain:
    """Security.framework SecItem API. An explicit keychain is only used by tests."""
    def __init__(self,directory,filename,keychain_path=None):
        self.path=Path(directory)/(Path(filename).stem+'.keychain.json')
        self.service='com.pixaxe0826.gptapikeyrice.'+hashlib.sha256(str(Path(directory).resolve()).encode()).hexdigest()[:24]
        self.account=Path(filename).stem;self.keychain_path=keychain_path
    def _libraries(self):
        if hasattr(self,'sec'):return
        self.sec=C.CDLL('/System/Library/Frameworks/Security.framework/Security')
        self.cf=C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        p=C.c_void_p
        for name,args,result in [
            ('CFStringCreateWithCString',[p,C.c_char_p,C.c_uint32],p),('CFDataCreate',[p,p,C.c_long],p),
            ('CFDictionaryCreateMutable',[p,C.c_long,p,p],p),('CFDictionarySetValue',[p,p,p],None),
            ('CFArrayCreate',[p,C.POINTER(p),C.c_long,p],p),('CFRelease',[p],None),
            ('CFDataGetLength',[p],C.c_long),('CFDataGetBytePtr',[p],p)]:
            fn=getattr(self.cf,name);fn.argtypes=args;fn.restype=result
        for name,args in [('SecItemCopyMatching',[p,C.POINTER(p)]),('SecItemAdd',[p,C.POINTER(p)]),('SecItemUpdate',[p,p]),('SecItemDelete',[p]),('SecKeychainOpen',[C.c_char_p,C.POINTER(p)])]:
            fn=getattr(self.sec,name);fn.argtypes=args;fn.restype=C.c_int32
    def _constant(self,name,lib=None):return C.c_void_p.in_dll(lib or self.sec,name).value
    def _dictionary(self,values,owned):
        keycb=C.addressof(C.c_byte.in_dll(self.cf,'kCFTypeDictionaryKeyCallBacks'))
        valcb=C.addressof(C.c_byte.in_dll(self.cf,'kCFTypeDictionaryValueCallBacks'))
        result=self.cf.CFDictionaryCreateMutable(None,0,keycb,valcb);owned.append(result)
        for key,value in values.items():self.cf.CFDictionarySetValue(result,self._constant(key),value)
        return result
    def _operation(self,operation,value=None):
        self._libraries();owned=[]
        def string(text):
            ref=self.cf.CFStringCreateWithCString(None,text.encode(),0x08000100);owned.append(ref);return ref
        try:
            values={'kSecClass':self._constant('kSecClassGenericPassword'),'kSecAttrService':string(self.service),'kSecAttrAccount':string(self.account)}
            if self.keychain_path:
                keychain=C.c_void_p();status=self.sec.SecKeychainOpen(os.fsencode(self.keychain_path),C.byref(keychain))
                self._check(status);owned.append(keychain.value)
                if operation=='add':values['kSecUseKeychain']=keychain.value
                else:
                    items=(C.c_void_p*1)(keychain.value)
                    callback=C.addressof(C.c_byte.in_dll(self.cf,'kCFTypeArrayCallBacks'))
                    array=self.cf.CFArrayCreate(None,items,1,callback);owned.append(array);values['kSecMatchSearchList']=array
            if operation=='read':
                values['kSecReturnData']=self._constant('kCFBooleanTrue',self.cf)
                values['kSecMatchLimit']=self._constant('kSecMatchLimitOne')
            if value is not None:
                buffer=C.create_string_buffer(value);data=self.cf.CFDataCreate(None,buffer,len(value));owned.append(data)
            query=self._dictionary(values,owned);out=C.c_void_p()
            if operation=='read':
                status=self.sec.SecItemCopyMatching(query,C.byref(out));self._check(status)
                try:return C.string_at(self.cf.CFDataGetBytePtr(out),self.cf.CFDataGetLength(out))
                finally:
                    if out:self.cf.CFRelease(out)
            if operation=='delete':
                status=self.sec.SecItemDelete(query)
                if status!=-25300:self._check(status)
                return
            changes=self._dictionary({'kSecValueData':data},owned)
            if operation=='update':self._check(self.sec.SecItemUpdate(query,changes));return
            self.cf.CFDictionarySetValue(query,self._constant('kSecValueData'),data)
            status=self.sec.SecItemAdd(query,None)
            if status==-25299:self._operation('update',value)
            else:self._check(status)
        finally:
            for ref in reversed(owned):
                if ref:self.cf.CFRelease(ref)
    @staticmethod
    def _check(status):
        if status:raise APIError('macOS 키체인에 접근하지 못했습니다 (OSStatus '+str(status)+'). 키체인 잠금·접근 승인을 확인하세요.',503)
    def load(self):
        if not self.path.exists():raise APIError('먼저 설정에서 API 키를 저장하세요.',401)
        return self._operation('read').decode('utf-8')
    def save(self,key):
        self._operation('add',key.encode())
        private_write(self.path,json.dumps({'backend':'macOS Keychain','service':self.service,'account':self.account}).encode())
    def delete(self):
        self._operation('delete');self.path.unlink(missing_ok=True)

class LinuxEncryptedStore:
    def __init__(self,directory,filename):
        self.directory=Path(directory)/'credentials'
        self.path=self.directory/(Path(filename).stem+'.aesgcm')
        self.master=self.directory/'master.key';self.aad=Path(filename).stem.encode()
    def _private(self,path,directory=False):
        entry=path.lstat()
        if path.is_symlink() or entry.st_uid!=os.getuid() or entry.st_mode&0o077 or not (stat.S_ISDIR(entry.st_mode) if directory else stat.S_ISREG(entry.st_mode)):
            raise APIError('Linux 키 저장소는 현재 계정 소유의 비공개 디렉터리(700)와 파일(600)이어야 합니다.',503)
    def _key(self,create=False):
        if create:self.directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        self._private(self.directory,True)
        if create and not self.master.exists():
            try:
                fd=os.open(self.master,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
                with os.fdopen(fd,'wb') as stream:stream.write(os.urandom(32));stream.flush();os.fsync(stream.fileno())
            except FileExistsError:pass
        self._private(self.master);key=self.master.read_bytes()
        if len(key)!=32:raise APIError('Linux 키 저장소의 마스터 키를 확인하세요.',503)
        return key
    def save(self,key):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        cipher=AESGCM(self._key(True));nonce=os.urandom(12)
        private_write(self.path,b'GPTL1'+nonce+cipher.encrypt(nonce,key.encode(),self.aad))
    def load(self):
        if not self.path.exists():raise APIError('먼저 설정에서 API 키를 저장하세요.',401)
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        try:
            key=self._key();self._private(self.path);data=self.path.read_bytes()
            if data[:5]!=b'GPTL1':raise ValueError()
            return AESGCM(key).decrypt(data[5:17],data[17:],self.aad).decode()
        except APIError:raise
        except Exception:raise APIError('Linux 키 저장소를 복호화하지 못했습니다. 원본 키 파일은 보존됐습니다.',503) from None
    def delete(self):
        if self.path.exists():self._private(self.path);self.path.unlink()
