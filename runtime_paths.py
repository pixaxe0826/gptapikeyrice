"""Source and frozen-application paths without writing into an application bundle."""
import os
from pathlib import Path
import shutil
import ssl
import sys
import subprocess
import threading

_spawn_lock=threading.RLock()
def external_popen(*args,**kwargs):
    """Restore host DLL lookup while starting an external Windows program."""
    if not (frozen() and os.name=='nt'):return subprocess.Popen(*args,**kwargs)
    import ctypes
    with _spawn_lock:
        kernel=ctypes.windll.kernel32
        kernel.SetDllDirectoryW.argtypes=[ctypes.c_wchar_p]
        kernel.SetDllDirectoryW(None)
        try:return subprocess.Popen(*args,**kwargs)
        finally:kernel.SetDllDirectoryW(str(resource_root()))

def frozen():return bool(getattr(sys,'frozen',False))
def resource_root():return Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parent)).resolve()
def default_data_dir():
    override=os.environ.get('GPT_LOCAL_DATA_DIR')
    if override:return Path(override).expanduser()
    if sys.platform=='darwin':return Path.home()/'Library/Application Support/GPT Local/data'
    if sys.platform=='win32':
        return Path(os.environ.get('LOCALAPPDATA',Path.home()/'AppData/Local'))/'GPTLocal/data' if frozen() else resource_root()/'data'
    return Path(os.environ.get('XDG_DATA_HOME',Path.home()/'.local/share'))/'gpt-local'
def coding_python():
    if not frozen():return sys.executable
    for name in ('python3','python'):
        path=shutil.which(name)
        if path and 'windowsapps' not in path.lower() and Path(path).resolve()!=Path(sys.executable).resolve() and not Path(path).resolve().is_relative_to(resource_root().resolve()):
            return path
    return None
def bundled_ruff():
    if frozen():
        directory = resource_root() / 'bin'
    else:
        from sysconfig import get_path
        directory = Path(get_path('scripts'))
    program = directory / ('ruff.exe' if os.name == 'nt' else 'ruff')
    return str(program) if program.is_file() and os.access(program,os.X_OK) else None

def shell_prefix():
    return ['powershell.exe','-NoProfile','-NonInteractive','-Command'] if os.name=='nt' else ['/bin/zsh' if sys.platform=='darwin' else '/bin/bash','-lc']
def browser_executable():
    if sys.platform=='darwin':candidates=['/Applications/Google Chrome.app/Contents/MacOS/Google Chrome','/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge']
    elif os.name=='nt':candidates=[os.path.join(os.environ.get('PROGRAMFILES','C:/Program Files'),'Google/Chrome/Application/chrome.exe'),os.path.join(os.environ.get('PROGRAMFILES(X86)','C:/Program Files (x86)'),'Microsoft/Edge/Application/msedge.exe')]
    else:candidates=[shutil.which(n) for n in ('google-chrome','chromium','chromium-browser','microsoft-edge')]
    return next((str(p) for p in candidates if p and Path(p).is_file()),None)
def tls_context():
    context=ssl.create_default_context()
    if frozen():
        import certifi
        context.load_verify_locations(certifi.where())
    return context
def external_environment():
    result=dict(os.environ)
    if frozen():
        for name in ('LD_LIBRARY_PATH','LIBPATH','DYLD_LIBRARY_PATH'):
            previous=result.pop(name+'_ORIG',None)
            if previous:result[name]=previous
            else:result.pop(name,None)
    return result
