import sys
import os
import json
import re
import time
import ssl
import traceback
import urllib.request
import urllib.error
import hashlib
import threading
import subprocess
import tempfile
import shutil
import pathlib

def show_native_error_dialog(title, message):
    """Exibe um alerta nativo do sistema com o erro exato caso ocorra uma falha ao abrir."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, str(message), str(title), 0x10)
    except Exception:
        print(f"[{title}] {message}")

try:
    import webview
except Exception as e:
    err_msg = f"Não foi possível carregar a biblioteca 'pywebview'.\n\nErro:\n{traceback.format_exc()}\n\nPor favor, execute 'pip install pywebview' no terminal."
    show_native_error_dialog("Erro ao Iniciar - NEXUS", err_msg)
    sys.exit(1)

APP_VERSION = "v0.1.9"

# ---------------------------------------------------------------------------
# NOTIFICAÇÕES DESKTOP E ÍCONE NA BARRA DE TAREFAS (WINDOWS)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# IDENTIDADE DO APP PARA O WINDOWS (AppUserModelID)
# ---------------------------------------------------------------------------
# O Windows so entrega um toast se o AppUserModelID (AUMID) informado
# corresponder a um app instalado - o que, para app nao-empacotado, significa
# um atalho no Menu Iniciar com a propriedade System.AppUserModel.ID.
#
# Sem isso, CreateToastNotifier("NEXUS") LEVANTA excecao, o codigo cai no
# fallback e usa o AUMID do proprio PowerShell. A notificacao aparece, mas
# assinada como "Windows PowerShell", com o icone do PowerShell - nao do NEXUS.
#
# Tres pecas precisam concordar, e as tres usam esta constante:
#   1. Este processo declara o AUMID no boot (SetCurrentProcessExplicitAppUserModelID)
#   2. O instalador grava o AUMID no atalho do Menu Iniciar (nexus_installer.iss)
#   3. O PowerShell do toast usa o mesmo AUMID
#
# Trocar este valor sem trocar no .iss quebra as notificacoes de forma
# silenciosa: elas voltam a aparecer como PowerShell.
# ---------------------------------------------------------------------------
APP_AUMID = "iamcaio.NEXUS"

_CHROME_ATIVO = False
_chrome_refs = []  # evita o GC do callback do WndProc


def _instalar_chrome_unico(window):
    """
    Remove a barra de titulo nativa do Windows (area nao-cliente) mantendo
    sombra, snap e redimensionamento. O header do app vira a unica barra.
    """
    global _CHROME_ATIVO
    try:
        import ctypes
        from ctypes import wintypes
        u32 = ctypes.windll.user32
        hwnd = int(window.native.Handle.ToInt64())
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        u32.GetWindowLongPtrW.restype = ctypes.c_void_p
        u32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.SetWindowLongPtrW.restype = ctypes.c_void_p
        u32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        u32.CallWindowProcW.restype = LRESULT
        u32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.DefWindowProcW.restype = LRESULT
        u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        WM_NCCALCSIZE, WM_NCHITTEST, WM_GETMINMAXINFO = 0x0083, 0x0084, 0x0024
        WM_SIZE, WM_MOVE = 0x0005, 0x0003
        WS_CAPTION = 0x00C00000
        BORDA = 6
        # Sem barra nativa o WinForms reaplica o tamanho a cada restauracao e a janela
        # cresce; guardamos o retangulo normal e o reimpomos ao sair de min/max.
        est = {"saved": None, "prev": 0, "lock": 0.0}

        def _reimpor(h):
            if est["saved"] and not u32.IsZoomed(h) and not u32.IsIconic(h):
                x, y, w, hh = est["saved"]
                u32.SetWindowPos(h, 0, x, y, w, hh, 0x0004 | 0x0010)

        def _guardar(h):
            # Ignora o que acontece logo apos restaurar: e o crescimento espurio.
            if time.time() < est["lock"]:
                return
            if not u32.IsZoomed(h) and not u32.IsIconic(h):
                r = wintypes.RECT()
                u32.GetWindowRect(h, ctypes.byref(r))
                est["saved"] = (r.left, r.top, r.right - r.left, r.bottom - r.top)
        orig = u32.GetWindowLongPtrW(hwnd, -4)
        u32.MonitorFromRect.restype = ctypes.c_void_p
        u32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
        u32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]

        class MINMAXINFO(ctypes.Structure):
            _fields_ = [("ptReserved", wintypes.POINT), ("ptMaxSize", wintypes.POINT),
                        ("ptMaxPosition", wintypes.POINT), ("ptMinTrackSize", wintypes.POINT),
                        ("ptMaxTrackSize", wintypes.POINT)]

        def _monitor_info(rect):
            """MONITORINFO do monitor que contem `rect` (ou o mais proximo)."""
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            hmon = u32.MonitorFromRect(ctypes.byref(rect), 2)  # NEAREST
            if not hmon or not u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                return None
            return mi

        def _sem_borda(h):
            # Fullscreen do pywebview/WinForms remove WS_CAPTION: nesse modo a janela
            # deve cobrir o monitor inteiro, entao nao interferimos.
            return not (u32.GetWindowLongPtrW(h, -16) or 0) & WS_CAPTION

        def proc(h, msg, wp, lp):
            try:
                if msg == WM_SIZE:
                    res = u32.CallWindowProcW(orig, h, msg, wp, lp)
                    if wp in (1, 2):
                        est["prev"] = wp
                    elif wp == 0:
                        if est["prev"] and est["saved"]:
                            est["prev"] = 0
                            est["lock"] = time.time() + 1.0
                            _reimpor(h)
                            # O WinForms reaplica o tamanho um pouco depois: reimpoe de novo.
                            for atraso in (0.1, 0.3, 0.7):
                                threading.Timer(atraso, _reimpor, (h,)).start()
                        else:
                            _guardar(h)
                    return res
                if msg == WM_MOVE:
                    res = u32.CallWindowProcW(orig, h, msg, wp, lp)
                    if not est["prev"]:
                        _guardar(h)
                    return res
                if msg == WM_GETMINMAXINFO and lp and not _sem_borda(h):
                    # Define de forma deterministica onde/quanto a janela ocupa ao
                    # maximizar: exatamente a area de trabalho do monitor atual.
                    # Evita a janela "estourar" ao voltar de minimizada/maximizada.
                    r = wintypes.RECT()
                    u32.GetWindowRect(h, ctypes.byref(r))
                    if r.left <= -30000:  # minimizada: usa o monitor primario
                        r = wintypes.RECT(0, 0, 1, 1)
                    mi = _monitor_info(r)
                    if mi:
                        info = ctypes.cast(lp, ctypes.POINTER(MINMAXINFO))[0]
                        info.ptMaxPosition.x = mi.rcWork.left - mi.rcMonitor.left
                        info.ptMaxPosition.y = mi.rcWork.top - mi.rcMonitor.top
                        info.ptMaxSize.x = mi.rcWork.right - mi.rcWork.left
                        info.ptMaxSize.y = mi.rcWork.bottom - mi.rcWork.top
                    return 0
                if msg == WM_NCCALCSIZE and wp:
                    # Sem barra nativa: a area cliente e a janela inteira. Nao mexe
                    # no retangulo quando minimizada ou em fullscreen sem borda.
                    if u32.IsZoomed(h) and not u32.IsIconic(h) and not _sem_borda(h):
                        # Maximizada: limita ao work area (respeita a barra de tarefas).
                        # Usa o retangulo PROPOSTO para achar o monitor (nao o da janela).
                        rc = ctypes.cast(lp, ctypes.POINTER(wintypes.RECT))
                        mi = _monitor_info(rc[0])
                        if mi:
                            rc[0] = mi.rcWork
                    return 0
                if msg == WM_NCHITTEST and not u32.IsZoomed(h):
                    x = ctypes.c_short(lp & 0xFFFF).value
                    y = ctypes.c_short((lp >> 16) & 0xFFFF).value
                    wr = wintypes.RECT()
                    u32.GetWindowRect(h, ctypes.byref(wr))
                    esq, dir_ = x < wr.left + BORDA, x >= wr.right - BORDA
                    top, bot = y < wr.top + BORDA, y >= wr.bottom - BORDA
                    if top and esq: return 13
                    if top and dir_: return 14
                    if bot and esq: return 16
                    if bot and dir_: return 17
                    if esq: return 10
                    if dir_: return 11
                    if top: return 12
                    if bot: return 15
            except Exception:
                pass
            return u32.CallWindowProcW(orig, h, msg, wp, lp)

        _guardar(hwnd)
        cb = WNDPROC(proc)
        _chrome_refs.append(cb)
        u32.SetWindowLongPtrW(hwnd, -4, ctypes.cast(cb, ctypes.c_void_p))
        # NOMOVE|NOSIZE|NOZORDER|NOACTIVATE|FRAMECHANGED
        u32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)
        _CHROME_ATIVO = True
        try:  # cantos arredondados do Win11
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
        except Exception:
            pass
    except Exception as e:
        print(f"[NEXUS] Barra unica indisponivel: {e}")


def _registrar_identidade_windows():
    """
    Declara o AUMID deste processo. Precisa rodar ANTES de criar a janela.

    Efeito colateral desejado: a janela do NEXUS passa a ser agrupada na barra
    de tarefas sob a identidade do app, e nao sob "python.exe".
    """
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_AUMID)
        return True
    except Exception as e:
        print(f"[NEXUS] Nao foi possivel registrar o AppUserModelID: {e}")
        return False


class WindowsNotifier:
    """Dispara notificações nativas do Windows (Toast Notifications) em segundo plano."""
    @staticmethod
    def notify(title, message, sound=True):
        def _run():
            try:
                _x = lambda v: str(v).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                clean_title = _x(title or "NEXUS").replace('"', '`"').replace('$', '`$').replace("'", "`'")
                clean_msg = _x(message or "").replace('"', '`"').replace('$', '`$').replace("'", "`'")
                audio_tag = '<audio src="ms-winsoundevent:Notification.Default" />' if sound else '<audio silent="true" />'
                
                ps_script = f'''
                try {{
                    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
                    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
                    
                    $template = @"
                    <toast>
                        <visual>
                            <binding template="ToastGeneric">
                                <text>{clean_title}</text>
                                <text>{clean_msg}</text>
                            </binding>
                        </visual>
                        {audio_tag}
                    </toast>
"@
                    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
                    $xml.LoadXml($template)
                    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
                    
                    try {{
                        # AUMID do NEXUS. Funciona porque o instalador grava
                        # System.AppUserModel.ID no atalho do Menu Iniciar.
                        # Resultado: o toast aparece assinado "NEXUS", com o
                        # icone do app.
                        $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("{APP_AUMID}")
                        $notifier.Show($toast)
                    }} catch {{
                        # Fallback: roda em versao portatil ou em execucao a
                        # partir do codigo, quando nao existe o atalho. A
                        # notificacao SAI, mas assinada como Windows
                        # PowerShell. Nao e o comportamento desejado - e o
                        # comportamento aceitavel para nao perder o aviso.
                        $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe")
                        $notifier.Show($toast)
                    }}
                }} catch {{ }}
                '''
                subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
                    capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
            except Exception as e:
                print(f"[Notifier] Erro ao disparar notificação: {e}")

        threading.Thread(target=_run, daemon=True).start()


class TaskbarOverlayHelper:
    """Gerencia o ícone de sobreposição (badge) no ícone da Barra de Tarefas do Windows."""
    _helper_cls = None
    _init_attempted = False

    @classmethod
    def _init_helper(cls):
        if cls._init_attempted:
            return cls._helper_cls
        cls._init_attempted = True
        try:
            import clr
            from System.CodeDom.Compiler import CodeDomProvider, CompilerParameters
            
            csharp_code = """
            using System;
            using System.Runtime.InteropServices;
            using System.Drawing;

            public static class TaskbarBadge {
                [ComImport]
                [Guid("ea1afb91-9e28-4b86-90e9-9e9f8a5eefaf")]
                [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
                private interface ITaskbarList3 {
                    void HrInit();
                    void AddTab(IntPtr hwnd);
                    void DeleteTab(IntPtr hwnd);
                    void ActivateTab(IntPtr hwnd);
                    void SetActiveAlt(IntPtr hwnd);
                    void MarkFullscreenWindow(IntPtr hwnd, int fFullscreen);
                    void SetProgressValue(IntPtr hwnd, ulong ullCompleted, ulong ullTotal);
                    void SetProgressState(IntPtr hwnd, int tbpFlags);
                    void RegisterTab(IntPtr hwndTab, IntPtr hwndMDI);
                    void UnregisterTab(IntPtr hwndTab);
                    void SetTabOrder(IntPtr hwndTab, IntPtr hwndInsertBefore);
                    void SetTabActive(IntPtr hwndTab, IntPtr hwndMDI, uint dwReserved);
                    void ThumbBarAddButtons(IntPtr hwnd, uint cButtons, IntPtr pButton);
                    void ThumbBarUpdateButtons(IntPtr hwnd, uint cButtons, IntPtr pButton);
                    void ThumbBarSetImageList(IntPtr hwnd, IntPtr himl);
                    void SetOverlayIcon(IntPtr hwnd, IntPtr hIcon, [MarshalAs(UnmanagedType.LPWStr)] string pszDescription);
                    void SetThumbnailTooltip(IntPtr hwnd, [MarshalAs(UnmanagedType.LPWStr)] string pszTip);
                    void SetThumbnailClip(IntPtr hwnd, IntPtr prcClip);
                }

                [ComImport]
                [Guid("56fdf344-fd6d-11d0-958a-006097c9a090")]
                [ClassInterface(ClassInterfaceType.None)]
                private class TaskbarList { }

                private static ITaskbarList3 _taskbar;

                static TaskbarBadge() {
                    try {
                        _taskbar = (ITaskbarList3)new TaskbarList();
                        _taskbar.HrInit();
                    } catch { }
                }

                [DllImport("user32.dll", CharSet = CharSet.Auto)]
                private static extern bool DestroyIcon(IntPtr handle);

                public static void SetBadge(IntPtr hwnd, string text, string desc) {
                    if (_taskbar == null || hwnd == IntPtr.Zero) return;
                    try {
                        if (string.IsNullOrEmpty(text)) {
                            _taskbar.SetOverlayIcon(hwnd, IntPtr.Zero, null);
                            return;
                        }

                        using (Bitmap bmp = new Bitmap(32, 32)) {
                            using (Graphics g = Graphics.FromImage(bmp)) {
                                g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
                                g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;

                                using (Brush bgBrush = new SolidBrush(Color.FromArgb(220, 38, 38))) {
                                    g.FillEllipse(bgBrush, 1, 1, 30, 30);
                                }
                                using (Pen borderPen = new Pen(Color.White, 2.0f)) {
                                    g.DrawEllipse(borderPen, 1, 1, 30, 30);
                                }

                                float fontSize = text.Length > 2 ? 10f : (text.Length > 1 ? 12f : 14f);
                                using (Font f = new Font("Arial", fontSize, FontStyle.Bold))
                                using (Brush textBrush = new SolidBrush(Color.White)) {
                                    StringFormat sf = new StringFormat();
                                    sf.Alignment = StringAlignment.Center;
                                    sf.LineAlignment = StringAlignment.Center;
                                    g.DrawString(text, f, textBrush, new RectangleF(0, 0, 32, 32), sf);
                                }
                            }

                            IntPtr hIcon = bmp.GetHicon();
                            try {
                                _taskbar.SetOverlayIcon(hwnd, hIcon, desc ?? "NEXUS");
                            } finally {
                                DestroyIcon(hIcon);
                            }
                        }
                    } catch { }
                }

                public static void Clear(IntPtr hwnd) {
                    if (_taskbar == null || hwnd == IntPtr.Zero) return;
                    try {
                        _taskbar.SetOverlayIcon(hwnd, IntPtr.Zero, null);
                    } catch { }
                }
            }
            """
            provider = CodeDomProvider.CreateProvider("CSharp")
            params = CompilerParameters()
            params.GenerateInMemory = True
            params.ReferencedAssemblies.Add("System.dll")
            params.ReferencedAssemblies.Add("System.Drawing.dll")
            params.ReferencedAssemblies.Add("System.Windows.Forms.dll")
            results = provider.CompileAssemblyFromSource(params, csharp_code)
            if not results.Errors.HasErrors:
                cls._helper_cls = results.CompiledAssembly.GetType("TaskbarBadge")
        except Exception as e:
            print(f"[TaskbarOverlay] Aviso: suporte a overlay não carregou: {e}")
        return cls._helper_cls

    @classmethod
    def find_main_hwnd(cls, window=None):
        try:
            if window and hasattr(window, "native") and window.native:
                if hasattr(window.native, "Handle"):
                    return int(window.native.Handle.ToInt64())
        except Exception:
            pass

        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            current_pid = os.getpid()
            found = []

            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def enum_cb(hwnd, lparam):
                if user32.IsWindowVisible(hwnd):
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    if pid.value == current_pid:
                        found.append(hwnd)
                return True

            user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
            if found:
                return found[0]
        except Exception:
            pass
        return 0

    @classmethod
    def set_overlay(cls, count, description="", window=None):
        try:
            helper = cls._init_helper()
            if not helper:
                return
            hwnd_val = cls.find_main_hwnd(window)
            if not hwnd_val:
                return
            from System import IntPtr
            hwnd_ptr = IntPtr(hwnd_val)
            if count is None or count <= 0:
                helper.GetMethod("Clear").Invoke(None, [hwnd_ptr])
            else:
                text = "99+" if count > 99 else str(count)
                desc = description or f"NEXUS - {count} tarefa(s) próxima(s) da data limite"
                helper.GetMethod("SetBadge").Invoke(None, [hwnd_ptr, text, desc])
        except Exception as e:
            print(f"[TaskbarOverlay] Erro ao aplicar overlay: {e}")

# ---------------------------------------------------------------------------
# CAMADA DE NUVEM (Firebase Realtime Database + Firebase Authentication)
# ---------------------------------------------------------------------------
# O MESMO banco atende os dois aplicativos sem misturar dados porque cada um
# grava embaixo do seu próprio ramo, e cada usuário embaixo do próprio UID:
#
#   /apps/nexus/users/<uid>/...       <- este aplicativo (NEXUS, atual)
#   /apps/donext/users/<uid>/...      <- ramo legado (doNext) mantido como backup
#   /apps/cogni/users/<uid>/...       <- o Cogni
#   /database/...                     <- onde o Cogni grava hoje (preservado)
#
# Nada aqui toca em /database, então o Cogni continua funcionando intacto.
# ---------------------------------------------------------------------------

APP_NAMESPACE = "nexus"

# Ramo antigo do app quando ele se chamava "doNext". NAO REMOVER: e a origem da
# migracao automatica. O nó legado nunca é apagado — vira backup permanente.
LEGACY_APP_NAMESPACE = "donext"

# ---------------------------------------------------------------------------
# Credenciais do projeto Firebase, já embutidas: o usuário final só informa
# e-mail e senha.
#
# Esta chave NÃO é secreta — ela apenas identifica o projeto e é visível em
# qualquer app Firebase. Quem impede o acesso aos dados são as Regras do
# Realtime Database, que exigem login e prendem cada usuário ao próprio UID.
# Por isso é essencial manter as Regras publicadas (firebase-rules.json).
# ---------------------------------------------------------------------------
FIREBASE_API_KEY = "AIzaSyAvB7jmXgziIMSG3JptOznthGQAP76LWXM"
FIREBASE_DB_URL = "https://cogni-data-default-rtdb.firebaseio.com"

IDENTITY_URL = "https://identitytoolkit.googleapis.com/v1/accounts"
TOKEN_URL = "https://securetoken.googleapis.com/v1/token"

# ---------------------------------------------------------------------------
# ATUALIZACAO AUTOMATICA
# ---------------------------------------------------------------------------
# O manifesto de versao mora no MESMO Firebase que voce ja administra, num nó
# de leitura publica. Publicar uma nova versao passa a ser: subir o instalador
# em qualquer host e editar um JSON de 6 linhas no console do Firebase.
#
#   /apps/nexus/_release/stable  ->  { version, url, sha256, notes, ... }
#
# O binario em si NAO fica no Firebase (banda cara). O campo "url" aponta para
# onde voce quiser: GitHub Releases, Cloudflare R2, S3, um servidor proprio.
#
# CANAL "beta": troque UPDATE_CHANNEL para testar antes de liberar para todos.
# ---------------------------------------------------------------------------
UPDATE_CHANNEL = "stable"
UPDATE_MANIFEST_URL = (
    f"{FIREBASE_DB_URL}/apps/{APP_NAMESPACE}/_release/{UPDATE_CHANNEL}.json"
)

# Intervalo minimo entre checagens automaticas (segundos). 6 horas.
UPDATE_CHECK_INTERVALO = 6 * 60 * 60

# FONTE PRINCIPAL desde a 0.1.7: o ultimo Release publicado no GitHub. Publicar
# uma versao e so rodar o release.ps1 - nada para colar no Firebase.
# O Firebase (/stable) virou reserva: so e lido se o GitHub nao responder, e fica
# parado na 6.3.23 (versao ponte) para quem ainda usa versoes antigas, que so
# sabem ler o Firebase ou comparam numeros sem a regra da serie 0.x.
# Atualizacao obrigatoria: escreva [obrigatoria] nas notas do Release.
GITHUB_REPO = "iamcaio/nexus"
GITHUB_RELEASE_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"

# Tamanho maximo aceito para o download, em bytes. Barreira contra um
# manifesto adulterado apontando para um arquivo gigante (DoS de disco).
UPDATE_TAMANHO_MAX = 400 * 1024 * 1024


def _versao_tupla(v):
    """'v6.1.2' -> (6, 1, 2). Trecho nao-numerico vira 0. Nunca levanta."""
    try:
        limpo = str(v or "").strip().lstrip("vV").split("-")[0].split("+")[0]
        partes = []
        for p in limpo.split(".")[:4]:
            digitos = "".join(c for c in p if c.isdigit())
            partes.append(int(digitos) if digitos else 0)
        while len(partes) < 3:
            partes.append(0)
        return tuple(partes)
    except Exception:
        return (0, 0, 0)


def _versao_chave(v):
    """Chave de ordenacao com SERIE na frente.

    A numeracao recomecou em v0.0.1 depois da 6.3.x. Toda versao 6.x ou maior
    pertence a serie antiga (0) e qualquer 0.x-5.x a serie nova (1), entao
    0.0.1 > 6.3.23. Quem ainda esta na 6.3.x chega aqui pela versao ponte
    6.3.23, que ja tem esta regra.
    """
    t = _versao_tupla(v)
    return ((0,) if t[0] >= 6 else (1,)) + t


def _versao_maior(a, b):
    """True se a > b comparando semanticamente, nao como texto.

    Detalhe que quebra comparacao por string: '6.10.0' > '6.9.0' e verdadeiro
    numericamente e FALSO alfabeticamente. Por isso a comparacao e por tupla.
    """
    return _versao_chave(a) > _versao_chave(b)


class AutoUpdater:
    """
    Verificacao e aplicacao de atualizacoes do NEXUS.

    Modelo de confianca, explicitado de proposito:
      * O manifesto e lido por HTTPS COM verificacao de certificado.
      * O instalador e baixado por HTTPS COM verificacao de certificado.
      * O arquivo baixado SO e executado se o SHA-256 conferir com o do
        manifesto. Sem hash no manifesto, o app se recusa a instalar.
      * O download vai para uma pasta do usuario, nunca para Program Files.

    Sem o passo do SHA-256, um auto-updater e uma porta de execucao remota de
    codigo. Ele nao e opcional.
    """

    def __init__(self, pasta_dados):
        self.pasta = os.path.join(pasta_dados, "updates")
        try:
            os.makedirs(self.pasta, exist_ok=True)
        except Exception:
            self.pasta = tempfile.gettempdir()
        self.arquivo_estado = os.path.join(self.pasta, "update_state.json")
        self.manifesto = None
        self.ultimo_erro = None
        self.ultima_checagem = 0
        self._prog = {"fase": "idle", "pct": 0, "recebido": 0,
                      "total": 0, "mensagem": ""}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ estado
    def _set(self, **kw):
        with self._lock:
            self._prog.update(kw)

    def progresso(self):
        with self._lock:
            return dict(self._prog)

    # --------------------------------------------------------- manifesto
    def verificar(self, forcar=False):
        """
        Le o manifesto e diz se existe versao nova.

        Devolve sempre um dict com 'status':
          up_to_date | update_available | error | throttled
        """
        agora = time.time()
        if not forcar and (agora - self.ultima_checagem) < UPDATE_CHECK_INTERVALO \
                and self.manifesto is not None:
            return self._resposta_do_manifesto()

        if _ssl_ctx_strict is None:
            return {"status": "error", "current": APP_VERSION,
                    "message": "Nao foi possivel montar um contexto TLS seguro "
                               "nesta maquina. Atualizacao desativada por seguranca."}

        self.ultima_checagem = agora
        # GitHub primeiro; o Firebase so entra se o GitHub nao responder.
        gh = self._consultar_github()
        fb, st = None, 200
        if not gh:
            st, corpo = _http_json(UPDATE_MANIFEST_URL, timeout=12, ctx=_ssl_ctx_strict)
            fb = corpo if (st == 200 and isinstance(corpo, dict) and corpo.get("version")) else None

        if not gh and st != 200:
            self.ultimo_erro = f"HTTP {st} ao ler o manifesto."
            return {"status": "error", "current": APP_VERSION,
                    "message": "Nao foi possivel consultar atualizacoes agora. "
                               "Verifique a conexao."}

        escolhido = gh or fb
        if not escolhido:
            # Nó ausente e sem Release: nao e erro do usuario, so nao ha versao nova.
            self.manifesto = None
            return {"status": "up_to_date", "current": APP_VERSION,
                    "message": "Nenhuma atualizacao publicada."}

        self.manifesto = escolhido
        return self._resposta_do_manifesto()

    def _consultar_github(self):
        """
        Le o ultimo Release do GitHub e devolve um manifesto no mesmo formato do
        Firebase, ou None. O hash vem do campo 'digest' do asset (sha256:...);
        sem ele o Release e ignorado, porque a instalacao exige SHA-256.
        """
        try:
            st, rel = _http_json(GITHUB_RELEASE_URL, timeout=12, ctx=_ssl_ctx_strict)
            if st != 200 or not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
                return None
            versao = str(rel.get("tag_name") or "").strip().lstrip("vV")
            if not versao:
                return None
            for a in rel.get("assets") or []:
                nome = str(a.get("name") or "")
                url = str(a.get("browser_download_url") or "")
                digest = str(a.get("digest") or "")
                if not (nome.lower().startswith("nexus-setup") and nome.lower().endswith(".exe")):
                    continue
                if not url.startswith(f"https://github.com/{GITHUB_REPO}/releases/download/"):
                    continue
                if not digest.lower().startswith("sha256:") or len(digest) != 71:
                    continue
                notas = str(rel.get("body") or "")
                obrig = bool(re.search(r"\[obrigat[oó]ria\]", notas, re.I))
                notas = re.sub(r"\s*\[obrigat[oó]ria\]\s*", "\n", notas, flags=re.I).strip()
                return {"version": versao, "kind": "installer", "url": url,
                        "sha256": digest[7:].lower(), "size": int(a.get("size") or 0),
                        "notes": notas[:2000], "mandatory": obrig, "source": "github"}
        except Exception:
            pass
        return None

    def _resposta_do_manifesto(self):
        m = self.manifesto or {}
        nova = m.get("version")
        if not nova or not _versao_maior(nova, APP_VERSION):
            return {"status": "up_to_date", "current": APP_VERSION,
                    "latest": nova or APP_VERSION}
        return {
            "status": "update_available",
            "current": APP_VERSION,
            "latest": nova,
            "notes": m.get("notes") or "",
            "size": m.get("size") or 0,
            "mandatory": bool(m.get("mandatory")),
            "kind": m.get("kind") or "installer",
            "hasHash": bool(m.get("sha256")),
        }

    # ---------------------------------------------------------- download
    def baixar_e_aplicar(self):
        """Roda em thread separada. Acompanhe por progresso()."""
        t = threading.Thread(target=self._fluxo, daemon=True)
        t.start()
        return {"status": "started"}

    def _fluxo(self):
        try:
            self._baixar_e_aplicar_sync()
        except Exception as e:
            self._set(fase="error", pct=0,
                      mensagem=f"{type(e).__name__}: {e}")

    def _baixar_e_aplicar_sync(self):
        m = self.manifesto
        if not m:
            r = self.verificar(forcar=True)
            m = self.manifesto
            if not m:
                self._set(fase="error", mensagem="Nenhuma versao publicada.")
                return

        url = (m.get("url") or "").strip()
        esperado = (m.get("sha256") or "").strip().lower()
        kind = (m.get("kind") or "installer").lower()

        if not url.lower().startswith("https://"):
            self._set(fase="error",
                      mensagem="O manifesto aponta para uma URL nao-HTTPS. "
                               "Instalacao bloqueada.")
            return
        if len(esperado) != 64:
            self._set(fase="error",
                      mensagem="O manifesto nao traz um SHA-256 valido. "
                               "Instalacao bloqueada por seguranca.")
            return
        if _ssl_ctx_strict is None:
            self._set(fase="error",
                      mensagem="Sem TLS verificavel nesta maquina. "
                               "Baixe a atualizacao manualmente.")
            return

        nome = os.path.basename(url.split("?")[0]) or "NEXUS-update.exe"
        destino = os.path.join(self.pasta, nome)
        parcial = destino + ".part"

        self._set(fase="downloading", pct=0, recebido=0, total=0,
                  mensagem="Baixando atualizacao...")

        h = hashlib.sha256()
        recebido = 0
        req = urllib.request.Request(
            url, headers={"User-Agent": f"NexusDesktop/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=60, context=_ssl_ctx_strict) as resp:
            total = int(resp.headers.get("Content-Length") or m.get("size") or 0)
            if total and total > UPDATE_TAMANHO_MAX:
                self._set(fase="error",
                          mensagem="Arquivo maior que o limite permitido.")
                return
            self._set(total=total)
            with open(parcial, "wb") as f:
                while True:
                    bloco = resp.read(262144)
                    if not bloco:
                        break
                    recebido += len(bloco)
                    if recebido > UPDATE_TAMANHO_MAX:
                        f.close()
                        os.remove(parcial)
                        self._set(fase="error",
                                  mensagem="Download excedeu o limite permitido.")
                        return
                    h.update(bloco)
                    f.write(bloco)
                    pct = int(recebido * 100 / total) if total else 0
                    self._set(pct=min(pct, 99), recebido=recebido)

        obtido = h.hexdigest().lower()
        if obtido != esperado:
            try:
                os.remove(parcial)
            except Exception:
                pass
            self._set(fase="error", pct=0,
                      mensagem="A verificacao de integridade FALHOU. O arquivo "
                               "baixado nao corresponde ao publicado e foi "
                               "descartado. Nada foi instalado.")
            return

        try:
            if os.path.exists(destino):
                os.remove(destino)
            os.rename(parcial, destino)
        except Exception as e:
            self._set(fase="error", mensagem=f"Falha ao salvar: {e}")
            return

        self._set(fase="verified", pct=100,
                  mensagem="Integridade confirmada. Iniciando instalacao...")
        time.sleep(0.6)

        if kind == "zip":
            self._aplicar_zip(destino)
        else:
            self._aplicar_instalador(destino)

    # ------------------------------------------------- aplicar: instalador
    def _aplicar_instalador(self, caminho):
        """
        Executa o instalador Inno Setup em modo silencioso e fecha o app.

        /SILENT              -> sem assistente, so a barra de progresso
        /CLOSEAPPLICATIONS   -> fecha o NEXUS em execucao
        /RESTARTAPPLICATIONS -> reabre o NEXUS ao terminar
        /NORESTART           -> nunca reinicia o Windows
        """
        try:
            self._set(fase="installing", pct=100,
                      mensagem="O instalador vai abrir e o NEXUS sera reiniciado.")
            subprocess.Popen(
                [caminho, "/SILENT", "/CLOSEAPPLICATIONS",
                 "/RESTARTAPPLICATIONS", "/NORESTART"],
                close_fds=True,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
            time.sleep(1.5)
            os._exit(0)
        except Exception as e:
            self._set(fase="error",
                      mensagem=f"Nao foi possivel iniciar o instalador: {e}")

    # -------------------------------------------------- aplicar: zip portatil
    def _aplicar_zip(self, caminho):
        """
        Versao portatil: extrai o zip e troca a pasta do app por um .bat que
        roda DEPOIS que o processo atual morre (Windows nao deixa sobrescrever
        um .exe em uso).
        """
        try:
            import zipfile
            extraido = os.path.join(self.pasta, "novo")
            if os.path.isdir(extraido):
                shutil.rmtree(extraido, ignore_errors=True)
            os.makedirs(extraido, exist_ok=True)
            with zipfile.ZipFile(caminho) as z:
                # Protecao contra zip-slip: nenhum membro pode escapar da pasta.
                base = os.path.abspath(extraido)
                for membro in z.namelist():
                    alvo = os.path.abspath(os.path.join(extraido, membro))
                    if not alvo.startswith(base + os.sep) and alvo != base:
                        self._set(fase="error",
                                  mensagem="Pacote de atualizacao invalido "
                                           "(caminho fora da pasta).")
                        return
                z.extractall(extraido)

            # Se o zip tem uma unica pasta raiz, usa o conteudo dela.
            itens = [os.path.join(extraido, n) for n in os.listdir(extraido)]
            if len(itens) == 1 and os.path.isdir(itens[0]):
                extraido = itens[0]

            destino_app = os.path.dirname(os.path.abspath(sys.executable))
            bat = os.path.join(self.pasta, "aplicar_update.bat")
            exe_nome = os.path.basename(sys.executable)
            with open(bat, "w", encoding="mbcs", errors="replace") as f:
                f.write(
                    "@echo off\r\n"
                    "chcp 65001 >nul\r\n"
                    "echo Aplicando atualizacao do NEXUS...\r\n"
                    ":wait\r\n"
                    f'tasklist /FI "IMAGENAME eq {exe_nome}" | find /I "{exe_nome}" >nul\r\n'
                    "if not errorlevel 1 (\r\n"
                    "  timeout /t 1 /nobreak >nul\r\n"
                    "  goto wait\r\n"
                    ")\r\n"
                    f'robocopy "{extraido}" "{destino_app}" /E /IS /IT /NFL /NDL /NJH /NJS /R:2 /W:1 >nul\r\n'
                    f'start "" "{os.path.join(destino_app, exe_nome)}"\r\n'
                    'del "%~f0"\r\n'
                )
            self._set(fase="installing", pct=100,
                      mensagem="Substituindo arquivos e reabrindo o NEXUS...")
            subprocess.Popen(["cmd", "/c", bat], close_fds=True,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            time.sleep(1.0)
            os._exit(0)
        except Exception as e:
            self._set(fase="error", mensagem=f"Falha ao aplicar o pacote: {e}")




# ---------------------------------------------------------------------------
# CONTEXTOS SSL
# ---------------------------------------------------------------------------
# Antes havia UM unico contexto sem verificacao de certificado. Isso era
# tolerável enquanto o app só lia JSON, mas passou a ser inaceitável quando
# passamos a BAIXAR E EXECUTAR um instalador: sem verificar o certificado,
# qualquer intermediário na rede poderia entregar um .exe malicioso.
#
# Agora existem dois contextos com propósitos distintos:
#   _ssl_ctx        -> tráfego de dados. Tenta verificar; se o Windows falhar
#                      na cadeia de certificados, cai para permissivo (mantém
#                      o app funcionando como antes).
#   _ssl_ctx_strict -> DOWNLOAD DE ATUALIZACAO. Nunca cai para permissivo.
#                      Se não conseguir validar o certificado, a atualização
#                      é abortada. Além disso o arquivo baixado só é executado
#                      após conferir o SHA-256 declarado no manifesto.
# ---------------------------------------------------------------------------
def _montar_ssl_strict():
    """Contexto com verificacao real de certificado. Usa certifi se existir."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    try:
        return ssl.create_default_context()
    except Exception:
        return None


_ssl_ctx_strict = _montar_ssl_strict()

# Contexto permissivo. MANTIDO APENAS como ultimo recurso para trafego de
# DADOS, nunca para autenticacao, e sempre deixando rastro em _TLS_DEGRADADO
# para a interface poder avisar o usuario.
_ssl_ctx_inseguro = ssl._create_unverified_context()

# Vira True se em algum momento tivermos caido para o contexto sem verificacao.
# A interface mostra um aviso vermelho quando isso acontece: uma conexao sem
# verificacao de certificado nao deve ser silenciosa.
_TLS_DEGRADADO = False
_TLS_MOTIVO = ""


def _http_json(url, payload=None, method="GET", timeout=15, ctx=None,
               permitir_fallback=False):
    """Requisição HTTP simples que devolve (status, dict|str). Nunca levanta.

    SEGURANCA — mudanca importante em relacao as versoes anteriores:

    Antes, TODO o trafego usava um contexto SSL sem verificacao de
    certificado. Isso significava que o e-mail e a SENHA enviados no login, e
    o token de acesso embutido na URL dos dados, podiam ser lidos por qualquer
    intermediario na rede: Wi-Fi de aeroporto, roteador comprometido, proxy
    corporativo que intercepta TLS. O atacante so precisava apresentar um
    certificado qualquer, e o app aceitava.

    Agora o padrao e VERIFICAR. O certifi vai empacotado no executavel, entao
    a verificacao funciona mesmo quando o repositorio de certificados do
    Windows esta quebrado — que era o motivo original da gambiarra.

    `permitir_fallback=True` autoriza, em ultimo caso, repetir a requisicao
    sem verificacao. Isso NUNCA e usado para autenticacao. Quando acontece,
    marca _TLS_DEGRADADO e a interface avisa.
    """
    global _TLS_DEGRADADO, _TLS_MOTIVO
    data = None
    headers = {"User-Agent": f"NexusDesktop/{APP_VERSION}"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    def _executar(contexto):
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=contexto) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw) if raw.strip() else None
            except json.JSONDecodeError:
                return resp.status, raw

    contexto = ctx or _ssl_ctx_strict
    try:
        if contexto is None:
            raise ssl.SSLError("Nenhum contexto TLS verificavel disponivel.")
        return _executar(contexto)
    except urllib.error.HTTPError as e:
        try:
            corpo = json.loads(e.read().decode("utf-8"))
        except Exception:
            corpo = {"error": {"message": str(e)}}
        return e.code, corpo
    except (ssl.SSLError, ssl.SSLCertVerificationError) as e:
        if not permitir_fallback:
            # Autenticacao e atualizacao morrem aqui, de proposito.
            return 0, {"error": {"message":
                "Nao foi possivel validar o certificado do servidor "
                f"({type(e).__name__}). A conexao foi recusada por seguranca. "
                "Verifique a data e a hora do computador e, se estiver em rede "
                "corporativa, se ha um proxy interceptando HTTPS."}}
        try:
            resultado = _executar(_ssl_ctx_inseguro)
            _TLS_DEGRADADO = True
            _TLS_MOTIVO = f"{type(e).__name__}: {e}"
            print(f"[NEXUS TLS] AVISO: conexao sem verificacao de certificado. {e}")
            return resultado
        except Exception as e2:
            return 0, {"error": {"message": f"{type(e2).__name__}: {e2}"}}
    except urllib.error.URLError as e:
        motivo = getattr(e, "reason", e)
        if isinstance(motivo, ssl.SSLError) and permitir_fallback:
            try:
                resultado = _executar(_ssl_ctx_inseguro)
                _TLS_DEGRADADO = True
                _TLS_MOTIVO = str(motivo)
                print(f"[NEXUS TLS] AVISO: conexao sem verificacao. {motivo}")
                return resultado
            except Exception as e2:
                return 0, {"error": {"message": f"{type(e2).__name__}: {e2}"}}
        return 0, {"error": {"message": f"{type(e).__name__}: {motivo}"}}
    except Exception as e:
        return 0, {"error": {"message": f"{type(e).__name__}: {e}"}}


def _mensagem_amigavel(codigo):
    """Traduz os códigos do Firebase Auth para algo legível."""
    return {
        "EMAIL_EXISTS": "Este e-mail já está cadastrado. Use 'Entrar'.",
        "EMAIL_NOT_FOUND": "E-mail não encontrado. Crie uma conta primeiro.",
        "INVALID_PASSWORD": "Senha incorreta.",
        "INVALID_LOGIN_CREDENTIALS": "E-mail ou senha incorretos.",
        "USER_DISABLED": "Esta conta foi desativada no console do Firebase.",
        "WEAK_PASSWORD : Password should be at least 6 characters":
            "A senha precisa ter ao menos 6 caracteres.",
        "INVALID_EMAIL": "E-mail inválido.",
        "TOO_MANY_ATTEMPTS_TRY_LATER : Access to this account has been temporarily disabled due to many failed login attempts. You can immediately restore it by resetting your password or you can try again later.":
            "Muitas tentativas. Aguarde alguns minutos e tente de novo.",
        "OPERATION_NOT_ALLOWED":
            "Login por e-mail/senha está desativado. Ative em Authentication > Sign-in method.",
        "TOKEN_EXPIRED": "Sessão expirada. Entre novamente.",
    }.get(str(codigo), str(codigo))


def _tem_conteudo(d):
    """True se o dicionário do banco tem algo além de estrutura vazia."""
    if not isinstance(d, dict):
        return False
    for chave in ("tasks", "projects", "categories", "notepad"):
        v = d.get(chave)
        if isinstance(v, (list, dict)) and len(v) > 0:
            return True
    perfil = d.get("userProfile")
    if isinstance(perfil, dict) and len(perfil) > 0:
        return True
    return False


def _contar_itens(d):
    """Quantos registros existem no banco, para mostrar ao usuário."""
    total = 0
    if isinstance(d, dict):
        for chave in ("tasks", "projects", "categories", "notepad"):
            v = d.get(chave)
            if isinstance(v, (list, dict)):
                total += len(v)
    return total


class CloudSync:
    """
    Autenticação e sincronização com o Firebase.

    Princípio de segurança adotado: a nuvem NUNCA sobrescreve dados locais bons
    por engano. A decisão de quem vence usa o carimbo `_meta.updatedAt`, e um
    lado vazio jamais substitui um lado com conteúdo.
    """

    def __init__(self, pasta_db):
        self.config_file = os.path.join(pasta_db, "cloud_config.json")
        self.session_file = os.path.join(pasta_db, "cloud_session.json")
        # Já vem embutido: o usuário final só informa e-mail e senha.
        self.api_key = FIREBASE_API_KEY.strip()
        self.db_url = FIREBASE_DB_URL.strip().rstrip("/")
        self.id_token = None
        self.refresh_token = None
        self.uid = None
        self.email = None
        self.expira_em = 0
        self.ultimo_erro = ""
        self._carregar_config()
        self._carregar_sessao()

    # -------------------------- configuração --------------------------- #
    def _carregar_config(self):
        """
        Sobrescrita opcional. Serve para apontar o app para outro projeto sem
        recompilar; se o arquivo não existir, valem as constantes embutidas.
        """
        try:
            if os.path.exists(self.config_file):
                with open(self.config_file, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                chave = (cfg.get("apiKey") or "").strip()
                url = (cfg.get("databaseURL") or "").strip().rstrip("/")
                if chave:
                    self.api_key = chave
                if url:
                    self.db_url = url
        except Exception as e:
            print(f"[Cloud] Config ilegível: {e}")

    def salvar_config(self, api_key, db_url):
        self.api_key = (api_key or "").strip()
        self.db_url = (db_url or "").strip().rstrip("/")
        try:
            with open(self.config_file, "w", encoding="utf-8") as f:
                json.dump({"apiKey": self.api_key, "databaseURL": self.db_url}, f, indent=2)
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    @property
    def configurado(self):
        return bool(self.api_key and self.db_url and not self.api_key.startswith("COLE_AQUI"))

    @property
    def logado(self):
        return bool(self.uid and self.refresh_token)

    # ---------------------------- sessão ------------------------------- #
    def _carregar_sessao(self):
        try:
            if os.path.exists(self.session_file):
                with open(self.session_file, "r", encoding="utf-8") as f:
                    s = json.load(f)
                self.refresh_token = s.get("refreshToken")
                self.uid = s.get("uid")
                self.email = s.get("email")
        except Exception as e:
            print(f"[Cloud] Sessão ilegível: {e}")

    def _salvar_sessao(self):
        try:
            with open(self.session_file, "w", encoding="utf-8") as f:
                json.dump({"refreshToken": self.refresh_token,
                           "uid": self.uid, "email": self.email}, f, indent=2)
        except Exception as e:
            print(f"[Cloud] Falha ao gravar sessão: {e}")

    def _limpar_sessao(self):
        self.id_token = self.refresh_token = self.uid = self.email = None
        self.expira_em = 0
        try:
            if os.path.exists(self.session_file):
                os.remove(self.session_file)
        except Exception:
            pass

    # --------------------------- autenticação -------------------------- #
    def _aplicar_resposta_auth(self, corpo):
        self.id_token = corpo.get("idToken")
        self.refresh_token = corpo.get("refreshToken")
        self.uid = corpo.get("localId") or corpo.get("user_id")
        if corpo.get("email"):
            self.email = corpo["email"]
        try:
            self.expira_em = time.time() + int(corpo.get("expiresIn", 3600)) - 120
        except Exception:
            self.expira_em = time.time() + 3300
        self._salvar_sessao()

    def criar_conta(self, email, senha):
        if not self.configurado:
            return {"status": "error", "message": "Configure a chave da API e a URL do banco primeiro."}
        st, corpo = _http_json(f"{IDENTITY_URL}:signUp?key={self.api_key}",
                               {"email": email, "password": senha, "returnSecureToken": True},
                               method="POST")
        if st == 200 and isinstance(corpo, dict) and corpo.get("idToken"):
            self._aplicar_resposta_auth(corpo)
            return {"status": "success", "uid": self.uid, "email": self.email}
        msg = (corpo or {}).get("error", {}).get("message", "Falha ao criar conta.")
        return {"status": "error", "message": _mensagem_amigavel(msg)}

    def entrar(self, email, senha):
        if not self.configurado:
            return {"status": "error", "message": "Configure a chave da API e a URL do banco primeiro."}
        st, corpo = _http_json(f"{IDENTITY_URL}:signInWithPassword?key={self.api_key}",
                               {"email": email, "password": senha, "returnSecureToken": True},
                               method="POST")
        if st == 200 and isinstance(corpo, dict) and corpo.get("idToken"):
            self._aplicar_resposta_auth(corpo)
            return {"status": "success", "uid": self.uid, "email": self.email}
        msg = (corpo or {}).get("error", {}).get("message", "Falha ao entrar.")
        return {"status": "error", "message": _mensagem_amigavel(msg)}

    def sair(self):
        self._limpar_sessao()
        return {"status": "success"}

    def _token_valido(self):
        """Garante um idToken vivo, renovando pelo refreshToken quando preciso."""
        if not self.refresh_token:
            return None
        if self.id_token and time.time() < self.expira_em:
            return self.id_token
        st, corpo = _http_json(
            f"{TOKEN_URL}?key={self.api_key}",
            {"grant_type": "refresh_token", "refresh_token": self.refresh_token},
            method="POST")
        if st == 200 and isinstance(corpo, dict) and corpo.get("id_token"):
            self.id_token = corpo["id_token"]
            self.refresh_token = corpo.get("refresh_token", self.refresh_token)
            self.uid = corpo.get("user_id", self.uid)
            try:
                self.expira_em = time.time() + int(corpo.get("expires_in", 3600)) - 120
            except Exception:
                self.expira_em = time.time() + 3300
            self._salvar_sessao()
            return self.id_token
        self.ultimo_erro = _mensagem_amigavel((corpo or {}).get("error", {}).get("message", "TOKEN_EXPIRED"))
        return None

    # ------------------------------ dados ------------------------------ #
    def _caminho_dados(self, token):
        # Cada app no seu ramo, cada usuário no seu UID: sem colisão.
        return f"{self.db_url}/apps/{APP_NAMESPACE}/users/{self.uid}/database.json?auth={token}"

    def _caminho_dados_legado(self, token):
        """Mesmo caminho, mas no ramo antigo (/apps/donext/...)."""
        return (f"{self.db_url}/apps/{LEGACY_APP_NAMESPACE}/users/{self.uid}"
                f"/database.json?auth={token}")

    def _caminho_marca_migracao(self, token):
        """Sinalizador que evita repetir a migração a cada login."""
        return (f"{self.db_url}/apps/{APP_NAMESPACE}/users/{self.uid}"
                f"/_migratedFrom.json?auth={token}")

    def migrar_ramo_legado(self):
        """
        Migração one-shot doNext -> NEXUS no Realtime Database.

        Regras de segurança que tornam isto reversível e idempotente:
          1. Só copia se o ramo NOVO estiver vazio. Nunca sobrescreve dado novo.
          2. Só copia se o ramo ANTIGO tiver conteúdo de verdade.
          3. NUNCA apaga o ramo antigo — ele fica como backup permanente.
          4. Grava um marcador /_migratedFrom para não tentar de novo.

        Devolve um dict com o que aconteceu, para a interface poder avisar.
        """
        if not (self.configurado and self.logado):
            return {"status": "skip", "reason": "offline"}
        token = self._token_valido()
        if not token:
            return {"status": "skip", "reason": "sem token"}

        # (4) Já migrado? Sai barato.
        st, marca = _http_json(self._caminho_marca_migracao(token))
        if st == 200 and marca:
            return {"status": "already", "reason": "marcador presente"}

        # (1) O ramo novo já tem dados? Então não há o que migrar.
        st_novo, novo = _http_json(self._caminho_dados(token))
        if st_novo == 200 and isinstance(novo, dict) and _tem_conteudo(novo):
            _http_json(self._caminho_marca_migracao(token),
                       "nao-necessario", method="PUT")
            return {"status": "already", "reason": "ramo novo já populado"}
        if st_novo in (401, 403):
            return {"status": "error",
                    "message": "Sem permissão de leitura no ramo NEXUS. "
                               "Publique as Regras do Realtime Database."}

        # (2) O ramo antigo tem conteúdo?
        st_old, antigo = _http_json(self._caminho_dados_legado(token))
        if st_old != 200 or not isinstance(antigo, dict) or not _tem_conteudo(antigo):
            _http_json(self._caminho_marca_migracao(token),
                       "sem-dados-legados", method="PUT")
            return {"status": "empty", "reason": "nada no ramo doNext"}

        # (3) Copia. O ramo antigo permanece intacto.
        st_put, corpo = _http_json(self._caminho_dados(token), antigo, method="PUT")
        if st_put not in (200, 201, 204):
            return {"status": "error",
                    "message": f"Falha ao gravar no ramo NEXUS (HTTP {st_put})."}

        _http_json(self._caminho_marca_migracao(token),
                   f"apps/{LEGACY_APP_NAMESPACE} em " + time.strftime("%Y-%m-%d %H:%M:%S"),
                   method="PUT")
        return {"status": "migrated", "items": _contar_itens(antigo)}

    def baixar(self):
        if not (self.configurado and self.logado):
            return {"status": "offline", "message": "Não conectado."}
        token = self._token_valido()
        if not token:
            return {"status": "auth_error", "message": self.ultimo_erro or "Sessão expirada."}
        st, corpo = _http_json(self._caminho_dados(token),
                               permitir_fallback=True)
        if st == 200:
            if corpo is None:
                return {"status": "empty"}
            if isinstance(corpo, dict):
                return {"status": "ok", "data": corpo}
            return {"status": "error", "message": "Formato inesperado vindo da nuvem."}
        if st in (401, 403):
            return {"status": "auth_error",
                    "message": "Sem permissão. Confira as Regras do Realtime Database."}
        return {"status": "error",
                "message": (corpo or {}).get("error", f"HTTP {st}") if isinstance(corpo, dict) else f"HTTP {st}"}

    def enviar(self, dados_dict):
        if not (self.configurado and self.logado):
            return {"status": "offline", "message": "Não conectado."}
        token = self._token_valido()
        if not token:
            return {"status": "auth_error", "message": self.ultimo_erro or "Sessão expirada."}
        st, corpo = _http_json(self._caminho_dados(token), dados_dict,
                               method="PUT", permitir_fallback=True)
        if st in (200, 201, 204):
            return {"status": "success"}
        if st in (401, 403):
            return {"status": "auth_error",
                    "message": "Sem permissão de escrita. Confira as Regras do banco."}
        return {"status": "error",
                "message": (corpo or {}).get("error", f"HTTP {st}") if isinstance(corpo, dict) else f"HTTP {st}"}

    def resumo(self):
        return {
            "configured": self.configurado,
            "signedIn": self.logado,
            "email": self.email,
            # uid, apiKey e o caminho completo NAO sao expostos a interface.
            "databaseURL": self.db_url,
        }



class NexusDesktopAPI:
    r"""
    Bridge Python entre a interface gráfica NEXUS e o sistema operacional.
    Persistência local segura em C:\NEXUS\db\tasks_db.json, com sincronização
    opcional para o Firebase Realtime Database e atualização automática.
    """
    def __init__(self):
        # ATENÇÃO: precisa começar com "_".
        # O pywebview enumera os atributos públicos da API para expô-los ao JS e,
        # ao encontrar um objeto não-chamável, entra dentro dele. O Window tem
        # propriedades (width, height, x, y) que fazem events.shown.wait(15).
        # Com o atributo público, a injeção de window.pywebview.api ficava presa
        # por até ~60s e o app concluía que a ponte não respondeu.
        self._window = None

        # Pasta raiz do app. Dentro dela, CADA CONTA tem a sua propria subpasta
        # (users/<uid>), para que dois usuarios no mesmo computador nunca
        # enxerguem os arquivos um do outro.
        self._migracao_disco = None
        self._base_dir = os.path.join(NEXUS_DATA_ROOT, "db")
        try:
            os.makedirs(self._base_dir, exist_ok=True)
            teste = os.path.join(self._base_dir, ".w")
            with open(teste, "w") as f:
                f.write("1")
            os.remove(teste)
        except Exception as e:
            if NEXUS_CUSTOM_DATA_ROOT:
                raise
            print(f"[NEXUS DB Init Warning] {e}")
            appdata = os.getenv("LOCALAPPDATA", os.path.expanduser("~"))
            self._base_dir = os.path.join(appdata, "NEXUS", "db")
            os.makedirs(self._base_dir, exist_ok=True)

        # Migracao de disco: quem ja usava o doNext tem os dados em C:\doNext\db.
        # Copiamos (nao movemos) uma unica vez. A pasta antiga permanece intacta
        # como rede de seguranca; se algo der errado o usuario nao perde nada.
        if not NEXUS_CUSTOM_DATA_ROOT:
            self._migrar_pasta_legada()

        self.AVATAR_MARKER = "@file"
        # So libera gravacao depois de uma leitura integra nesta sessao.
        self.load_ok = False
        # Sincronizacao opcional com o Firebase (privada: "_" evita que o
        # pywebview entre no objeto ao enumerar a API).
        self._cloud = CloudSync(self._base_dir)
        self._ultimo_sync = None

        # Atualizacao automatica. A checagem roda em thread separada para nao
        # atrasar a abertura da janela nem um milissegundo.
        self._updater = AutoUpdater(self._base_dir)
        self._update_cache = None
        threading.Thread(target=self._checar_update_em_background,
                         daemon=True).start()

        self._aplicar_caminhos_do_usuario()

    # ------------------------------------------------------------------ #
    # Migração doNext -> NEXUS (disco)
    # ------------------------------------------------------------------ #
    def _migrar_pasta_legada(self):
        r"""
        Copia C:\doNext\db -> C:\NEXUS\db uma única vez.

        Decisões deliberadas:
          * COPIA, não move. A pasta antiga fica como backup. Custa alguns MB
            e elimina a classe de bug mais caro que existe: perda de dados.
          * Só age se o destino estiver vazio. Se o usuário já tem dados no
            NEXUS, nada acontece.
          * Deixa um arquivo .migrado no destino como marcador.
          * Qualquer exceção é engolida com log: uma migração que falha não
            pode impedir o app de abrir.
        """
        marcador = os.path.join(self._base_dir, ".migrado_de_donext")
        if os.path.exists(marcador):
            return

        candidatos = [
            r"C:\doNext\db",
            os.path.join(os.getenv("LOCALAPPDATA", os.path.expanduser("~")),
                         "doNext", "db"),
        ]
        origem = next((c for c in candidatos
                       if os.path.isdir(c) and os.path.abspath(c) != os.path.abspath(self._base_dir)),
                      None)
        if not origem:
            try:
                with open(marcador, "w", encoding="utf-8") as f:
                    f.write("nada a migrar")
            except Exception:
                pass
            return

        # Destino já tem dados? Então não mexe.
        try:
            ja_tem = any(
                n not in (".migrado_de_donext", ".w")
                for n in os.listdir(self._base_dir)
            )
        except Exception:
            ja_tem = False
        if ja_tem:
            try:
                with open(marcador, "w", encoding="utf-8") as f:
                    f.write("destino ja populado; migracao dispensada")
            except Exception:
                pass
            return

        copiados = 0
        try:
            import shutil
            for raiz, _dirs, arquivos in os.walk(origem):
                rel = os.path.relpath(raiz, origem)
                destino = self._base_dir if rel == "." else os.path.join(self._base_dir, rel)
                os.makedirs(destino, exist_ok=True)
                for nome in arquivos:
                    try:
                        shutil.copy2(os.path.join(raiz, nome), os.path.join(destino, nome))
                        copiados += 1
                    except Exception as e:
                        print(f"[NEXUS Migracao] {nome}: {e}")
            with open(marcador, "w", encoding="utf-8") as f:
                f.write(f"origem={origem} arquivos={copiados} "
                        f"em={time.strftime('%Y-%m-%d %H:%M:%S')}")
            print(f"[NEXUS Migracao] {copiados} arquivo(s) copiado(s) de {origem}")
            # Só reporta quando algo foi realmente copiado. Uma pasta antiga
            # existente porém vazia não é uma migração e não merece aviso.
            if copiados > 0:
                self._migracao_disco = {"origem": origem, "arquivos": copiados}
        except Exception as e:
            print(f"[NEXUS Migracao] Falhou (o app segue normalmente): {e}")

    # ------------------------------------------------------------------ #
    # Isolamento por conta
    # ------------------------------------------------------------------ #
    def _pasta_do_usuario(self):
        """
        Pasta de dados da conta atual. Sem conta, usa uma pasta neutra, de modo
        que o modo "somente neste computador" tambem fique separado.
        """
        if self._cloud.logado and self._cloud.uid:
            return os.path.join(self._base_dir, "users", self._cloud.uid)
        return os.path.join(self._base_dir, "local")

    def _aplicar_caminhos_do_usuario(self):
        """
        Reaponta os arquivos para a pasta da conta atual. Chamado no inicio e
        sempre que entra ou sai uma conta: sem isso o cache da conta anterior
        continuaria em uso e vazaria para a proxima.
        """
        pasta = self._pasta_do_usuario()
        try:
            os.makedirs(pasta, exist_ok=True)
        except Exception as e:
            print(f"[NEXUS] Falha ao preparar pasta da conta: {e}")

        self.data_file = os.path.join(pasta, "tasks_db.json")
        self.backup_file = self.data_file + ".bak"
        # O avatar e base64 e pode ter varios MB; fica fora do banco para nao
        # atravessar a ponte Python->JS no boot.
        self.avatar_file = os.path.join(pasta, "avatar.dat")

        # Troca de conta invalida a leitura anterior: bloqueia a gravacao ate
        # que os dados da nova conta tenham sido lidos com sucesso.
        self.load_ok = False
        self._ultimo_sync = None

        if not os.path.exists(self.data_file):
            try:
                self._write_atomic('{"categories":[],"projects":[],"tasks":[],"notepad":[],"userProfile":{}}')
            except Exception as e:
                print(f"[NEXUS] Falha ao criar banco da conta: {e}")

    # ------------------------------------------------------------------ #
    # Nuvem: configuração, conta e status (expostos ao JS)
    # ------------------------------------------------------------------ #
    def cloud_status(self):
        r = self._cloud.resumo()
        r["lastSync"] = self._ultimo_sync
        return r

    def cloud_save_config(self, api_key, database_url):
        return self._cloud.salvar_config(api_key, database_url)

    def cloud_sign_up(self, email, password):
        r = self._cloud.criar_conta(email, password)
        if r.get("status") == "success":
            self._aplicar_caminhos_do_usuario()
            # Conta nova nao tem dado legado, mas marcamos para nao checar sempre.
            try:
                r["migracao"] = self._cloud.migrar_ramo_legado()
            except Exception as e:
                r["migracao"] = {"status": "error", "message": str(e)}
        return r

    def cloud_sign_in(self, email, password):
        r = self._cloud.entrar(email, password)
        if r.get("status") == "success":
            self._aplicar_caminhos_do_usuario()
            # Ponto exato da migracao de nuvem: temos UID e token validos, e
            # ainda nao lemos nada. Se falhar, o login continua valido.
            try:
                r["migracao"] = self._cloud.migrar_ramo_legado()
            except Exception as e:
                r["migracao"] = {"status": "error", "message": str(e)}
        return r

    def cloud_migrate_legacy(self):
        """Permite disparar a migração manualmente pela interface."""
        try:
            return self._cloud.migrar_ramo_legado()
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def migration_report(self):
        """O que a migração de disco fez neste boot (None se nada fez)."""
        return self._migracao_disco

    def cloud_sign_out(self):
        r = self._cloud.sair()
        self._aplicar_caminhos_do_usuario()
        return r

    def cloud_push_now(self):
        """Envia o estado local atual para a nuvem, sob demanda."""
        try:
            if not os.path.exists(self.data_file):
                return {"status": "error", "message": "Nada local para enviar."}
            with open(self.data_file, "r", encoding="utf-8-sig") as f:
                dados = json.loads(f.read())
            res = self._cloud.enviar(dados)
            if res.get("status") == "success":
                self._ultimo_sync = time.strftime("%H:%M:%S")
            return res
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def cloud_pull_now(self):
        """Traz o que está na nuvem e substitui o local (ação explícita)."""
        res = self._cloud.baixar()
        if res.get("status") != "ok":
            return res
        try:
            texto = json.dumps(res["data"], ensure_ascii=False)
            self._write_atomic(texto)
            self._ultimo_sync = time.strftime("%H:%M:%S")
            return {"status": "success", "data": texto}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    @staticmethod
    def _carimbo(d):
        """Lê o _meta.updatedAt de um dicionário de estado (0 se não houver)."""
        try:
            return int((d.get("_meta") or {}).get("updatedAt") or 0)
        except Exception:
            return 0

    @staticmethod
    def _peso(d):
        """
        Quantidade de conteúdo que o usuário realmente criou.

        Categorias ficam de fora de propósito: uma instalação nova gera a
        categoria "Geral" e a nota de boas-vindas sozinha. Se elas contassem,
        um app recém-instalado pareceria "cheio" e poderia sobrescrever a
        máquina que tem o trabalho de verdade.
        """
        try:
            tarefas = len(d.get("tasks") or [])
            projetos = len(d.get("projects") or [])
            notas = len(d.get("notepad") or [])
            # Desconta a nota de boas-vindas criada automaticamente.
            if notas == 1:
                titulo = str((d["notepad"][0] or {}).get("title", "")).lower()
                if "bem-vindo" in titulo:
                    notas = 0
            return tarefas + projetos + notas
        except Exception:
            return 0

    def set_window(self, window):
        self._window = window

    # --- Controles da janela (barra unica) ---
    def win_chrome(self):
        return bool(_CHROME_ATIVO)

    def _hwnd(self):
        return int(self._window.native.Handle.ToInt64())

    def win_minimize(self):
        import ctypes
        ctypes.windll.user32.ShowWindow(self._hwnd(), 6)

    def win_toggle_maximize(self):
        import ctypes
        u = ctypes.windll.user32
        h = self._hwnd()
        u.ShowWindow(h, 9 if u.IsZoomed(h) else 3)
        return bool(u.IsZoomed(h))

    def win_is_maximized(self):
        import ctypes
        return bool(ctypes.windll.user32.IsZoomed(self._hwnd()))

    def win_close(self):
        self._window.destroy()

    # Mover/redimensionar: o WebView2 engole o mouse na area cliente, entao o
    # arraste e dirigido pelo JS (begin/step) lendo o cursor global aqui.
    def _cur(self):
        import ctypes
        from ctypes import wintypes
        pt = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y

    def _rect(self):
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        ctypes.windll.user32.GetWindowRect(self._hwnd(), ctypes.byref(r))
        return r.left, r.top, r.right, r.bottom

    def win_drag_begin(self, edge=""):
        self._drag = {"edge": edge, "cur": self._cur(), "rect": self._rect(), "restored": False}

    def win_drag_step(self):
        import ctypes
        u = ctypes.windll.user32
        d = getattr(self, "_drag", None)
        if not d:
            return
        cx, cy = self._cur()
        dx, dy = cx - d["cur"][0], cy - d["cur"][1]
        l, t, r, b = d["rect"]
        h = self._hwnd()
        flags = 0x0004 | 0x0010  # NOZORDER | NOACTIVATE
        if not d["edge"]:
            if u.IsZoomed(h):
                if abs(dx) + abs(dy) < 4:
                    return
                w0 = r - l
                u.ShowWindow(h, 9)  # restaura e recentra sob o cursor
                l2, t2, r2, b2 = self._rect()
                nl, nt = int(cx - (cx - l) / max(w0, 1) * (r2 - l2)), max(cy - 20, 0)
                d["rect"] = (nl, nt, nl + (r2 - l2), nt + (b2 - t2))
                d["cur"] = (cx, cy)
                u.SetWindowPos(h, 0, nl, nt, 0, 0, flags | 0x0001)
                return
            u.SetWindowPos(h, 0, l + dx, t + dy, 0, 0, flags | 0x0001)  # NOSIZE
            return
        e = d["edge"]
        MINW, MINH = 960, 640
        if "w" in e: l = min(l + dx, r - MINW)
        if "e" in e: r = max(r + dx, l + MINW)
        if "n" in e: t = min(t + dy, b - MINH)
        if "s" in e: b = max(b + dy, t + MINH)
        u.SetWindowPos(h, 0, l, t, r - l, b - t, flags)

    def win_drag_end(self):
        self._drag = None

    def get_db_path(self):
        return self.data_file

    # ------------------------------------------------------------------ #
    # Captura rapida (Ctrl+Alt+N em qualquer lugar do Windows)
    # ------------------------------------------------------------------ #
    _qc_win = None
    _qc_status = "iniciando"

    def _qc_abrir(self):
        w = self._qc_win
        if not w:
            return
        try:
            w.show()
            try:
                import ctypes
                h = int(w.native.Handle.ToInt64())
                ctypes.windll.user32.ShowWindow(h, 9)
                ctypes.windll.user32.SetForegroundWindow(h)
            except Exception:
                pass
            # Sem foco no controle WebView2 o teclado (Enter/Esc) nao chega a pagina.
            try:
                from System import Action
                f = w.native
                f.Invoke(Action(lambda: (f.Activate(), f.webview.Focus())))
            except Exception:
                pass
            w.evaluate_js("window.nxQcReset && nxQcReset()")
        except Exception as e:
            print(f"[NEXUS] Falha ao abrir a captura rapida: {e}")

    def quick_capture_hide(self):
        try:
            if self._qc_win:
                self._qc_win.hide()
        except Exception:
            pass
        return True

    def quick_capture_status(self):
        return {"status": self._qc_status, "atalho": "Ctrl+Alt+N"}

    def quick_capture_add(self, texto):
        """A tarefa nasce no estado da janela principal (e la que mora o banco)."""
        try:
            texto = str(texto or "").strip()[:300]
            if not texto or not self._window:
                return {"ok": False, "msg": "Digite o texto da tarefa."}
            r = self._window.evaluate_js("nxQuickAdd(%s)" % json.dumps(texto))
            if not r:
                return {"ok": False, "msg": "O NEXUS ainda esta carregando. Tente de novo."}
            return {"ok": True, "msg": str(r)}
        except Exception as e:
            return {"ok": False, "msg": f"Erro: {e}"}

    def get_app_version(self):
        return APP_VERSION

    # ------------------------------------------------------------------ #
    # Notificações e Taskbar Badge (Windows)
    # ------------------------------------------------------------------ #
    def send_desktop_notification(self, title, message, sound=True):
        """Envia uma notificação Toast nativa no Windows para alertar sobre prazos."""
        try:
            WindowsNotifier.notify(title, message, sound=bool(sound))
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def update_taskbar_badge(self, count, description=""):
        """Atualiza ou remove o badge numérico no ícone do NEXUS na barra de tarefas do Windows."""
        try:
            win = self._window or (webview.windows[0] if webview.windows else None)
            TaskbarOverlayHelper.set_overlay(count, description, window=win)
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------ #
    # Atualizacao automatica (expostos ao JS)
    # ------------------------------------------------------------------ #
    def _checar_update_em_background(self):
        """Espera o app abrir e so depois consulta o manifesto."""
        try:
            time.sleep(6)
            self._update_cache = self._updater.verificar(forcar=True)
        except Exception as e:
            self._update_cache = {"status": "error", "message": str(e),
                                  "current": APP_VERSION}

    def update_cached(self):
        """Resultado da checagem automatica. None enquanto nao terminou."""
        return self._update_cache

    def update_check_now(self):
        """Checagem manual, disparada pelo botao da interface."""
        try:
            self._update_cache = self._updater.verificar(forcar=True)
            return self._update_cache
        except Exception as e:
            return {"status": "error", "message": str(e), "current": APP_VERSION}

    def update_install(self):
        """Inicia download + verificacao + instalacao. Acompanhe via update_progress."""
        try:
            return self._updater.baixar_e_aplicar()
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def update_progress(self):
        try:
            return self._updater.progresso()
        except Exception as e:
            return {"fase": "error", "pct": 0, "mensagem": str(e)}

    def update_channel_info(self):
        """Diagnostico: onde o app procura atualizacao e se o TLS esta ok."""
        return {
            "channel": UPDATE_CHANNEL,
            "manifest": UPDATE_MANIFEST_URL.split("?")[0],
            "tlsVerificavel": _ssl_ctx_strict is not None,
            "tlsDegradado": _TLS_DEGRADADO,
            "tlsMotivo": _TLS_MOTIVO,
            "pasta": self._updater.pasta,
        }

    def security_status(self):
        """
        Estado de seguranca da conexao, para a interface poder avisar.

        `tlsDegradado` vira True se em algum momento uma requisicao de DADOS
        teve de ser repetida sem verificar o certificado. Isso nunca acontece
        com login nem com atualizacao — esses recusam e falham. Mas o usuario
        precisa saber, porque significa que alguem ou alguma coisa esta no meio
        da conexao: antivirus com inspecao HTTPS, proxy corporativo, ou algo
        pior.
        """
        return {
            "tlsVerificavel": _ssl_ctx_strict is not None,
            "tlsDegradado": _TLS_DEGRADADO,
            "motivo": _TLS_MOTIVO,
            "authSempreVerificado": True,
        }

    def open_external(self, url):
        """Abre um link no navegador padrao (usado no fallback manual)."""
        try:
            u = str(url or "")
            if not (u.startswith("https://") or u.startswith("http://")):
                return {"status": "error", "message": "URL invalida."}
            import webbrowser
            webbrowser.open(u)
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ---------------------- avatar em arquivo separado ---------------------- #
    def _extract_avatar(self, parsed):
        """
        Se o objeto tiver um avatar embutido, grava-o à parte e deixa apenas um
        marcador no banco. Devolve True quando houve extração.
        """
        try:
            perfil = parsed.get("userProfile")
            if not isinstance(perfil, dict):
                return False
            av = perfil.get("avatar")
            if not isinstance(av, str) or not av or av == self.AVATAR_MARKER:
                return False

            with open(self.avatar_file + ".tmp", "w", encoding="utf-8") as f:
                f.write(av)
                f.flush()
                os.fsync(f.fileno())
            os.replace(self.avatar_file + ".tmp", self.avatar_file)
            perfil["avatar"] = self.AVATAR_MARKER
            return True
        except Exception as e:
            print(f"[NEXUS Avatar Write Warning] {e}")
            return False

    def get_avatar(self):
        """Carregado sob demanda, depois que a interface já renderizou."""
        try:
            if os.path.exists(self.avatar_file):
                with open(self.avatar_file, "r", encoding="utf-8") as f:
                    dado = f.read().strip()
                return dado or None
        except Exception as e:
            print(f"[NEXUS Avatar Read Warning] {e}")
        return None

    def clear_avatar(self):
        try:
            if os.path.exists(self.avatar_file):
                os.remove(self.avatar_file)
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def _write_atomic(self, json_str):
        """
        Grava em .tmp no mesmo diretório e troca com os.replace(), que é atômico.
        Uma queda no meio da gravação deixa o arquivo antigo intacto em vez de
        um JSON truncado. Sem BOM na escrita: o BOM já é tratado na leitura.
        """
        tmp_file = self.data_file + ".tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            f.write(json_str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, self.data_file)

    def save_state_to_disk(self, json_str):
        """Salva as tarefas, notas do Vault e configurações no arquivo JSON local com atomicidade."""
        try:
            if not self.load_ok:
                return {"status": "blocked",
                        "message": "Gravação bloqueada: o banco ainda não foi lido com sucesso."}

            if not json_str or not str(json_str).strip():
                return {"status": "error", "message": "Dados vazios não gravados."}

            # Valida antes de tocar no arquivo: um erro de serialização no
            # front-end nunca deve substituir um banco bom por lixo.
            try:
                parsed = json.loads(json_str)
            except json.JSONDecodeError as e:
                return {"status": "error", "message": f"JSON inválido: {e}"}

            if not isinstance(parsed, dict):
                return {"status": "error", "message": "A raiz precisa ser um objeto JSON."}

            # Se o front-end mandou um avatar embutido (troca de foto), ele sai
            # para o arquivo próprio antes da gravação: o banco fica sempre leve.
            self._extract_avatar(parsed)

            # Carimbo de atualização: é o que decide quem vence quando o mesmo
            # usuário mexe no app em duas máquinas diferentes.
            parsed["_meta"] = {"updatedAt": int(time.time() * 1000),
                               "app": APP_NAMESPACE, "version": APP_VERSION}
            json_str = json.dumps(parsed, ensure_ascii=False)

            # Preserva a versão anterior antes de sobrescrever.
            try:
                if os.path.exists(self.data_file) and os.path.getsize(self.data_file) > 0:
                    import shutil
                    shutil.copyfile(self.data_file, self.backup_file)
            except Exception:
                pass

            # O disco vem primeiro: se a rede falhar, os dados já estão salvos.
            self._write_atomic(json_str)

            resultado = {"status": "success", "file": self.data_file,
                         "bytes": len(json_str.encode("utf-8")), "cloud": "off"}

            if self._cloud.configurado and self._cloud.logado:
                envio = self._cloud.enviar(parsed)
                resultado["cloud"] = envio.get("status", "error")
                if envio.get("status") == "success":
                    self._ultimo_sync = time.strftime("%H:%M:%S")
                    resultado["lastSync"] = self._ultimo_sync
                else:
                    # Sem rede não é erro: o local está gravado e sobe depois.
                    resultado["cloudMessage"] = envio.get("message", "")
            return resultado
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def load_state_from_disk(self):
        """
        Lê os dados locais diretamente do disco no boot da aplicação.
        Retorna sempre um dicionário com 'status', para que o front-end
        diferencie "banco vazio" de "falha na leitura" — é essa distinção
        que impede o app de sobrescrever dados bons com um estado vazio.
        """
        self.load_ok = False
        vazio = '{"categories":[],"projects":[],"tasks":[],"notepad":[],"userProfile":{}}'

        try:
            if not os.path.exists(self.data_file):
                self._write_atomic(vazio)
                self.load_ok = True
                return {"status": "empty", "data": vazio, "file": self.data_file}

            with open(self.data_file, "r", encoding="utf-8-sig") as f:
                content = f.read()

            if not content or not content.strip():
                self.load_ok = True
                return {"status": "empty", "data": vazio, "file": self.data_file}

            try:
                parsed = json.loads(content)
            except json.JSONDecodeError as e:
                # Tenta o backup antes de desistir.
                try:
                    if os.path.exists(self.backup_file):
                        with open(self.backup_file, "r", encoding="utf-8-sig") as f:
                            bkp = f.read()
                        json.loads(bkp)
                        self.load_ok = True
                        return {"status": "ok", "data": bkp, "file": self.data_file,
                                "recovered": True}
                except Exception:
                    pass

                # Preserva o arquivo problemático em vez de apagá-lo.
                quarentena = None
                try:
                    import datetime
                    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                    quarentena = f"{self.data_file}.corrupt_{stamp}"
                    os.replace(self.data_file, quarentena)
                except Exception:
                    pass

                return {"status": "corrupt", "file": self.data_file,
                        "quarantine": quarentena,
                        "message": f"JSON inválido na linha {e.lineno}, coluna {e.colno}."}

            if not isinstance(parsed, dict):
                return {"status": "corrupt", "file": self.data_file,
                        "message": "A raiz do arquivo não é um objeto JSON."}

            # Migração/otimização: tira o avatar embutido e regrava o banco
            # enxuto, para que a ponte transfira poucos KB em vez de MB.
            if self._extract_avatar(parsed):
                content = json.dumps(parsed, ensure_ascii=False)
                try:
                    self._write_atomic(content)
                except Exception as e:
                    print(f"[NEXUS Avatar Split Warning] {e}")

            self.load_ok = True

            # ---------------- Reconciliação com a nuvem ----------------
            # Regras, em ordem:
            #   1) lado vazio nunca substitui lado com conteúdo;
            #   2) entre dois lados com conteúdo, vence o carimbo mais recente;
            #   3) qualquer falha de rede é ignorada — o local segue valendo.
            cloud_info = {"state": "off"}
            if self._cloud.configurado and self._cloud.logado:
                res = self._cloud.baixar()
                estado = res.get("status")

                if estado == "ok":
                    remoto = res["data"]
                    t_local, t_remoto = self._carimbo(parsed), self._carimbo(remoto)
                    p_local, p_remoto = self._peso(parsed), self._peso(remoto)

                    if t_remoto > t_local and p_remoto >= p_local:
                        # Nuvem mais nova e não menor: adota a nuvem.
                        content = json.dumps(remoto, ensure_ascii=False)
                        parsed = remoto
                        try:
                            self._write_atomic(content)
                        except Exception as e:
                            print(f"[Cloud] Falha ao gravar cache local: {e}")
                        cloud_info = {"state": "pulled", "at": time.strftime("%H:%M:%S"),
                                      "items": p_remoto}

                    elif t_remoto > t_local and p_remoto < p_local:
                        # Nuvem mais nova PORÉM com menos conteúdo. É o caso
                        # clássico de um app recém-instalado em outra máquina
                        # ter subido um banco quase vazio. Aqui não se decide
                        # sozinho: mantém o local e avisa o usuário.
                        cloud_info = {"state": "conflict",
                                      "at": time.strftime("%H:%M:%S"),
                                      "localItems": p_local, "cloudItems": p_remoto}

                    elif t_local > t_remoto:
                        if p_local >= p_remoto:
                            env = self._cloud.enviar(parsed)
                            cloud_info = {"state": "pushed" if env.get("status") == "success" else "push_failed",
                                          "at": time.strftime("%H:%M:%S"),
                                          "items": p_local, "message": env.get("message", "")}
                        else:
                            # Local mais novo mas com menos conteúdo: mesma
                            # cautela, na direção contrária.
                            cloud_info = {"state": "conflict",
                                          "at": time.strftime("%H:%M:%S"),
                                          "localItems": p_local, "cloudItems": p_remoto}
                    else:
                        cloud_info = {"state": "in_sync", "at": time.strftime("%H:%M:%S")}

                elif estado == "empty":
                    # Primeira sincronização desta conta: semeia a nuvem.
                    env = self._cloud.enviar(parsed)
                    cloud_info = {"state": "seeded" if env.get("status") == "success" else "push_failed",
                                  "at": time.strftime("%H:%M:%S"),
                                  "message": env.get("message", "")}
                else:
                    cloud_info = {"state": estado or "error",
                                  "message": res.get("message", "")}

                if cloud_info.get("at"):
                    self._ultimo_sync = cloud_info["at"]

            return {
                "status": "ok",
                "data": content,
                "file": self.data_file,
                "hasAvatar": os.path.exists(self.avatar_file),
                "cloud": cloud_info,
                "account": self._cloud.resumo(),
                "stats": {
                    "tasks": len(parsed.get("tasks") or []),
                    "projects": len(parsed.get("projects") or []),
                    "categories": len(parsed.get("categories") or []),
                    "notepad": len(parsed.get("notepad") or []),
                },
            }
        except Exception as e:
            print(f"[NEXUS DB Read Error] {e}")
            return {"status": "error", "file": self.data_file, "message": str(e)}

    def save_file_native(self, content, default_name, file_format):
        try:
            win = self._window or (webview.windows[0] if webview.windows else None)
            if not win:
                return {"status": "error", "message": "Janela não inicializada."}
            
            if file_format == "json":
                file_types = ('Backup NEXUS (*.json)', 'All Files (*.*)')
            elif file_format == "csv":
                file_types = ('CSV Files (*.csv)', 'All Files (*.*)')
            else:
                file_types = ('Excel Files (*.xlsx)', 'All Files (*.*)')
            result = win.create_file_dialog(
                webview.SAVE_DIALOG,
                save_filename=default_name,
                file_types=file_types
            )
            if result:
                save_path = result if isinstance(result, str) else result[0]
                with open(save_path, "w", encoding="utf-8-sig") as f:
                    f.write(content)
                return {"status": "success", "path": save_path}
            return {"status": "cancelled"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def pick_file_native(self):
        try:
            win = self._window or (webview.windows[0] if webview.windows else None)
            if not win:
                return {"status": "error", "message": "Janela não inicializada."}

            result = win.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False)
            if result:
                file_path = result[0] if isinstance(result, (list, tuple)) else result
                file_path = os.path.normpath(file_path)
                return {
                    "status": "success",
                    "path": file_path,
                    "name": os.path.basename(file_path),
                    "size": os.path.getsize(file_path) if os.path.exists(file_path) else 0
                }
            return {"status": "cancelled"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # Extensoes que o Windows EXECUTA em vez de abrir. os.startfile() nelas
    # equivale a rodar codigo. Como o caminho vem do banco (que sincroniza da
    # nuvem) e da interface (que renderiza HTML), tratamos como nao-confiavel.
    EXTENSOES_EXECUTAVEIS = {
        ".exe", ".com", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe",
        ".js", ".jse", ".wsf", ".wsh", ".msi", ".msp", ".scr", ".pif",
        ".hta", ".cpl", ".jar", ".reg", ".lnk", ".url", ".inf", ".application",
        ".gadget", ".msc", ".sct", ".shb", ".shs", ".ws",
    }

    def open_external_target(self, target_path):
        try:
            if not target_path:
                return {"status": "error", "message": "Caminho não informado."}
            target_str = str(target_path).strip('"\'')

            if target_str.lower().startswith(("http://", "https://")):
                import webbrowser
                webbrowser.open(target_str)
            elif ":" in target_str.split("\\")[0].split("/")[0][2:]:
                # Bloqueia esquemas como file:, javascript:, ms-msdt:, search-ms:
                # Um caminho do Windows tem ':' so na posicao 1 (C:\...).
                return {"status": "error",
                        "message": "Tipo de link não permitido por segurança."}
            else:
                clean_path = os.path.normpath(target_str)

                ext = os.path.splitext(clean_path)[1].lower()
                if ext in self.EXTENSOES_EXECUTAVEIS:
                    return {"status": "error",
                            "message": f"Por segurança, o NEXUS não abre arquivos "
                                       f"'{ext}', que o Windows executaria como "
                                       f"programa.\n\nAbra manualmente se confia "
                                       f"na origem:\n{clean_path}"}

                if os.path.exists(clean_path):
                    if sys.platform == "win32":
                        os.startfile(clean_path)
                    elif sys.platform == "darwin":
                        import subprocess
                        subprocess.call(["open", clean_path])
                    else:
                        import subprocess
                        subprocess.call(["xdg-open", clean_path])
                else:
                    return {"status": "error", "message": f"Arquivo não encontrado no disco:\n{clean_path}"}
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

# ---------------------------------------------------------------------------
# INTERFACE LOCAL (sem CDN)
# ---------------------------------------------------------------------------
# Antes a interface dependia de CDNs a cada abertura: o Tailwind chegava como
# um COMPILADOR que rodava no navegador (sempre pela rede, nunca um arquivo
# fixo), alem de Font Awesome e fontes. Sem internet, a tela abria sem estilo
# nenhum. Agora tudo vai dentro de vendor\\ (empacotado pelo nexus.spec) e o
# Tailwind e um CSS estatico pre-compilado.
#
# A nuvem (login, dados, atualizacao) continua igual: abrir a interface sem
# internet nao significa sincronizar sem internet.
# ---------------------------------------------------------------------------
NEXUS_CUSTOM_DATA_ROOT = os.environ.get("NEXUS_DATA_ROOT")
NEXUS_DATA_ROOT = os.path.abspath(NEXUS_CUSTOM_DATA_ROOT or r"C:\NEXUS")
UI_LOCAL_PATH = os.path.join(NEXUS_DATA_ROOT, "ui")


def _recursos_dir():
    """Pasta dos arquivos empacotados pelo PyInstaller (vendor). Em modo
    desenvolvimento cai na pasta do proprio script."""
    base = getattr(sys, '_MEIPASS', None)
    if base:
        return base
    return os.path.dirname(os.path.abspath(__file__))


def _vendor_dir_uri():
    """URI file:// absoluta da pasta vendor, sem barra no final."""
    return pathlib.Path(os.path.join(_recursos_dir(), 'vendor')).as_uri()


def _escrever_ui_local(nome_arquivo, html_str):
    """Grava o HTML em disco e devolve a URI file:// dele. Precisa ser um
    arquivo de verdade: so assim os caminhos file:// de vendor resolvem do
    jeito que o navegador espera. Reescrito a cada boot, para uma atualizacao
    do .exe nunca deixar um index.html velho para tras."""
    html_final = html_str.replace('__VENDOR__', _vendor_dir_uri())
    pastas = [UI_LOCAL_PATH]
    if not NEXUS_CUSTOM_DATA_ROOT:
        pastas.append(os.path.join(os.environ.get('APPDATA') or tempfile.gettempdir(), 'NEXUS', 'ui'))
    ultimo_erro = None
    for pasta in pastas:
        try:
            os.makedirs(pasta, exist_ok=True)
            caminho = os.path.join(pasta, nome_arquivo)
            with open(caminho, 'w', encoding='utf-8') as f:
                f.write(html_final)
            return pathlib.Path(caminho).as_uri()
        except OSError as e:
            ultimo_erro = e
    raise ultimo_erro


QC_HTML = r"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8"><title>NEXUS - Captura rapida</title>
<link rel="stylesheet" href="__VENDOR__/fonts/google-sans-flex.css">
<link rel="stylesheet" href="__VENDOR__/fontawesome/css/all.min.css">
<style>
  html, body { margin:0; height:100%; background:#0a0a0a; color:#d3d3d3; font-family:'Google Sans Flex','Segoe UI',sans-serif; overflow:hidden; user-select:none; }
  .box { box-sizing:border-box; height:100%; border:1px solid #262626; border-radius:10px; padding:12px 14px 10px; display:flex; flex-direction:column; gap:8px; }
  .top { display:flex; align-items:center; gap:10px; }
  .ico { color:#6b7280; font-size:13px; width:16px; text-align:center; }
  input { flex:1; background:#050505; border:1px solid #262626; border-radius:8px; padding:9px 12px; color:#e5e5e5; font-size:14px; outline:none; font-family:inherit; }
  input::placeholder { color:#5a5a5e; }
  input:focus { border-color:#4272c4; }
  .hint { font-size:11px; color:#6b7280; padding-left:26px; }
  .hint b { color:#9ca3af; font-weight:600; }
  .ok { color:#9ca3af; }
  .ok::before { content:'\f00c'; font-family:'Font Awesome 6 Free'; font-weight:900; color:#4272c4; margin-right:6px; }
  .err { color:#fb7185; }
</style></head>
<body><div class="box">
  <div class="top"><i class="ico fa-solid fa-plus"></i><input id="q" placeholder="Nova tarefa... ex: Ligar para o dentista amanhã #pessoal !alta" maxlength="300" autocomplete="off" spellcheck="false"></div>
  <div class="hint" id="h"><b>Enter</b> cria · <b>Esc</b> fecha · datas: hoje, amanhã, sexta, 25/11 · <b>#projeto</b> · <b>!alta</b> · toda segunda</div>
</div>
<script>
  const q = document.getElementById('q'), h = document.getElementById('h');
  const dica = h.innerHTML;
  function api() { return window.pywebview && window.pywebview.api; }
  window.nxQcReset = function () { q.value = ''; h.className = 'hint'; h.innerHTML = dica; setTimeout(() => q.focus(), 30); };
  q.addEventListener('keydown', async e => {
    if (e.key === 'Escape') { e.preventDefault(); api() && api().quick_capture_hide(); }
    if (e.key !== 'Enter' || !q.value.trim()) return;
    e.preventDefault();
    const texto = q.value; q.value = '';
    try {
      const r = await api().quick_capture_add(texto);
      h.className = 'hint ' + (r && r.ok ? 'ok' : 'err');
      h.textContent = (r && r.msg) || 'Nao foi possivel criar a tarefa.';
      if (r && r.ok) setTimeout(() => api().quick_capture_hide(), 1100);
    } catch (err) { h.className = 'hint err'; h.textContent = 'Erro: ' + err; }
  });
  window.addEventListener('blur', () => { setTimeout(() => { if (!document.hasFocus()) api() && api().quick_capture_hide(); }, 150); });
  window.addEventListener('pywebviewready', () => q.focus());
</script></body></html>"""


def _iniciar_atalho_global(api):
    """Registra Ctrl+Alt+N no Windows inteiro. A thread tem o proprio loop de
    mensagens: RegisterHotKey entrega WM_HOTKEY na fila da thread que registrou."""
    def loop():
        try:
            import ctypes
            from ctypes import wintypes
            u32 = ctypes.windll.user32
            MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, VK_N, WM_HOTKEY = 0x1, 0x2, 0x4000, 0x4E, 0x0312
            if not u32.RegisterHotKey(None, 1, MOD_ALT | MOD_CONTROL | MOD_NOREPEAT, VK_N):
                api._qc_status = "indisponivel"
                return
            api._qc_status = "ok"
            msg = wintypes.MSG()
            while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    threading.Thread(target=api._qc_abrir, daemon=True).start()
        except Exception as e:
            api._qc_status = "erro"
            print(f"[NEXUS] Atalho global indisponivel: {e}")
    threading.Thread(target=loop, daemon=True).start()


HTML_CONTENT = r"""<!DOCTYPE html>
<html lang="pt-BR" class="dark h-full">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>NEXUS</title>

    <!-- ===================================================================
         POLITICA DE SEGURANCA DE CONTEUDO (CSP)
         ===================================================================
         Nao elimina XSS sozinha — o app tem todo o JS inline, entao
         'unsafe-inline' e inevitavel sem uma reescrita grande. O que ela FAZ:

           script-src  -> um <script src="http://site-do-atacante/x.js">
                          injetado numa nota nao carrega.
           connect-src -> impede que codigo injetado exfiltre suas tarefas
                          para um servidor de terceiros via fetch.
           object-src  -> mata <object>, <embed>, <applet>.
           base-uri    -> impede sequestro de URLs relativas via <base>.
           form-action -> impede que um <form> injetado poste seus dados fora.
    -->
    <meta http-equiv="Content-Security-Policy" content="
        default-src 'self';
        script-src 'self' file: 'unsafe-inline' 'unsafe-eval';
        style-src 'self' file: 'unsafe-inline';
        font-src 'self' file: data:;
        img-src 'self' data: blob:;
        connect-src 'self' https://cogni-data-default-rtdb.firebaseio.com https://identitytoolkit.googleapis.com https://securetoken.googleapis.com;
        object-src 'none';
        base-uri 'none';
        form-action 'none';
    ">

    <!-- Tailwind pre-compilado, Font Awesome e fontes: tudo local, em vendor\.
         Nenhum CDN. O Tailwind e regenerado a cada vez que se usa uma classe
         nova (build_tools\tailwind.config.js). -->
    <link rel="stylesheet" href="__VENDOR__/tailwind.local.css">
    <link rel="stylesheet" href="__VENDOR__/fontawesome/css/all.min.css">
    <link rel="stylesheet" href="__VENDOR__/fonts/inter.css">
    <link rel="stylesheet" href="__VENDOR__/fonts/google-sans-flex.css">

    <style>
        
        html, body {
            height: 100% !important;
            width: 100% !important;
            margin: 0 !important;
            padding: 0 !important;
            overflow: hidden !important;
            /* Base do app inteiro. As classes text-xs / text-[10px] do Tailwind
               são relativas a este valor, então subir aqui aumenta tudo junto,
               mantendo as proporções entre título, rótulo e legenda. */
            font-size: 16px;
        }

        /* ---------- Arredondamento global ----------
           O app usava cantos de 3-4px. Aqui todos os elementos ganham um raio
           maior de uma vez, sem precisar reescrever classe por classe. */
        .rounded-sm  { border-radius: 6px !important; }
        .rounded     { border-radius: 9px !important; }
        .rounded-md  { border-radius: 10px !important; }
        .rounded-lg  { border-radius: 12px !important; }
        .rounded-xl  { border-radius: 14px !important; }
        .rounded-2xl { border-radius: 18px !important; }
        .notion-card { border-radius: 12px !important; }
        input:not([type="checkbox"]):not([type="radio"]),
        select, textarea, button { border-radius: 9px; }
        /* Caixas de seleção e botões redondos continuam circulares */
        .rounded-full { border-radius: 9999px !important; }
        /* As caixinhas de marcar (16px) ficariam um círculo com raio 9px.
           Aqui elas viram quadrados bem arredondados, que é o efeito desejado. */
        .rounded.border.w-4, .rounded.border.w-3\.5, .rounded.border.w-5 { border-radius: 6px !important; }
        input[type="checkbox"] { border-radius: 6px; }
        body {
            font-family: "Google Sans Flex", ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Inter", sans-serif;
            background-color: #000000;
            color: #d3d3d3;
            user-select: none;
        }

        .notion-btn {
            background-color: transparent;
            border: 1px solid transparent;
            transition: all 0.12s ease-in-out;
            color: #b4b4b4;
        }
        .notion-btn:hover {
            background-color: rgba(255, 255, 255, 0.055);
            color: #efefef;
        }
        .notion-btn.active {
            background-color: rgba(255, 255, 255, 0.08);
            color: #ffffff;
            font-weight: 600;
        }

        /* ---------- Árvore do Vault: linhas-guia ----------
           Cada nível desenha um segmento vertical ligando o pai aos filhos e
           um "cotovelo" horizontal até cada item, para dar de bater o olho e
           saber de qual ramo cada nota faz parte. */
        :root { --tree-line: #3a3a3a; --tree-line-ativa: #4272c4; --tree-indent: 16px; }

        .note-node     { position: relative; }
        .note-row-wrap { position: relative; }
        /* Todo o recuo de nível vem daqui, um único lugar. */
        .note-children { position: relative; padding-left: var(--tree-indent); }

        /* As linhas são puramente decorativas: sem pointer-events elas ficavam
           POR CIMA do chevron (são pseudo-elementos posicionados) e engoliam o
           clique de recolher em toda nota aninhada. */
        .note-node::before, .note-node::after,
        .note-row-wrap::before, .note-row-wrap::after { pointer-events: none; }

        /* Linha que atravessa o nó inteiro, ligando este filho ao próximo. */
        .note-children > .note-node:not(:last-child)::before {
            content: '';
            position: absolute;
            left: 7px; top: 0; bottom: 0;
            width: 1px;
            background: var(--tree-line);
        }
        /* No último filho a linha desce só até o meio da linha e fecha o ramo. */
        .note-children > .note-node:last-child > .note-row-wrap::before {
            content: '';
            position: absolute;
            left: 7px; top: 0;
            height: 50%;
            width: 1px;
            background: var(--tree-line);
        }
        /* Cotovelo horizontal, sempre no centro vertical da linha (top:50%),
           então acompanha qualquer mudança de altura ou de tamanho de fonte. */
        .note-children > .note-node > .note-row-wrap::after {
            content: '';
            position: absolute;
            left: 7px; top: 50%;
            width: 9px; height: 1px;
            background: var(--tree-line);
        }
        /* Ramo da nota aberta fica destacado */
        .note-node.no-caminho > .note-row-wrap::after,
        .note-node.no-caminho > .note-row-wrap::before,
        .note-node.no-caminho:not(:last-child)::before { background: var(--tree-line-ativa); }

        .note-toggle {
            width: 18px; height: 18px;
            display: flex; align-items: center; justify-content: center;
            border-radius: 5px;
            color: #8a8a8e;
            flex-shrink: 0;
            /* Fica acima de qualquer decoração e garante o próprio alvo de clique */
            position: relative;
            z-index: 2;
            pointer-events: auto;
            transition: transform .15s ease, background-color .12s ease, color .12s ease;
        }
        .note-toggle:hover { background: rgba(255,255,255,0.09); color: #fff; }
        .note-toggle.recolhido { transform: rotate(-90deg); }
        .note-toggle-vazio { width: 18px; flex-shrink: 0; }

        /* Arrastar e soltar no Vault */
        .note-drag-origem { opacity: 0.4; }
        .note-drop-antes  { box-shadow: inset 0 2px 0 #4272c4; }
        .note-drop-depois { box-shadow: inset 0 -2px 0 #4272c4; }
        .note-drop-dentro { background: rgba(66,114,196,0.2) !important; outline: 1px dashed #4272c4; outline-offset: -1px; }

        /* Contador de subnotas escondidas */
        .note-badge-filhos {
            font-size: 9px;
            font-family: ui-monospace, "JetBrains Mono", monospace;
            background: rgba(66,114,196,0.14);
            color: #7fd0ef;
            border: 1px solid rgba(66,114,196,0.25);
            border-radius: 999px;
            padding: 0 5px;
            line-height: 15px;
            flex-shrink: 0;
        }

        .notion-card {
            background-color: transparent;
            border: 1px solid transparent;
            transition: all 0.15s ease-in-out;
        }
        .notion-card:hover {
            background-color: rgba(255, 255, 255, 0.07);
        }
        .notion-card.selected {
            border-color: #4272c4;
            background-color: rgba(66, 114, 196, 0.08);
        }


        /* ---- Icones 2D cinza: decorativos ficam cinza; os personalizaveis
           (categoria, projeto, nota) levam .cg-keep e preservam a cor. ---- */
        i[class*="text-sky-"]:not(.cg-keep), i[class*="text-amber-"]:not(.cg-keep), i[class*="text-purple-"]:not(.cg-keep),
        i[class*="text-emerald-"]:not(.cg-keep), i[class*="text-blue-"]:not(.cg-keep), i[class*="text-cyan-"]:not(.cg-keep),
        i[class*="text-green-"]:not(.cg-keep), i[class*="text-yellow-"]:not(.cg-keep), i[class*="text-orange-"]:not(.cg-keep),
        i[class*="text-pink-"]:not(.cg-keep), i[class*="text-indigo-"]:not(.cg-keep), i[class*="text-violet-"]:not(.cg-keep) { color: #8a8a8e !important; }
        .nav-btn.active i:not(.cg-keep) { color: #d3d3d3 !important; }


        /* ---- Tema preto: azul marinho nos icones/destaques, sidebar estilo Claude ---- */
        html, body { background: #000000 !important; }
        [class*="bg-sky-"] { background-color: rgba(66,114,196,0.16) !important; }
        [class*="border-sky-"] { border-color: rgba(66,114,196,0.38) !important; }
        [class*="text-sky-"]:not(i) { color: #7ca3e6 !important; }
        i.cg-keep { color: #4272c4 !important; }
        aside { background: #000000 !important; border-right: 1px solid #1c1c1c !important; }
        aside .nav-btn { padding: 8px 10px !important; font-size: 14px !important; border-radius: 9px !important; gap: 12px !important; color: #c8c8cc; }
        aside .nav-btn:hover { background: rgba(255,255,255,0.06) !important; }
        aside .nav-btn.active { background: #171717 !important; color: #ffffff !important; }
        aside .uppercase { text-transform: none !important; letter-spacing: 0 !important; font-size: 12px !important; font-weight: 500 !important; color: #7d7d82 !important; }
        aside hr { border: 0 !important; margin: 10px 0 2px !important; }
        .seg-tab { padding: 9px 0; border-radius: 9px; font-size: 14px; font-weight: 500; }
        .pane-tab { display:flex; align-items:center; gap:6px; padding:6px 10px; border-radius:8px 8px 0 0; font-size:12px; max-width:190px; cursor:pointer; color:#8a8a8e; border:1px solid transparent; border-bottom:0; }
        .pane-tab:hover { background: rgba(255,255,255,0.05); }
        .pane-tab.ativa { background:#000; color:#fff; border-color:#262626; font-weight:600; }
        .note-pane { border-right: 1px solid #262626; }
        .note-pane:last-child { border-right: 0; }
        .note-pane.foco .pane-tabbar { box-shadow: inset 0 2px 0 #4272c4; }
        .tab-drop { background: rgba(66,114,196,0.25) !important; }


        /* ---- Tipografia unica (mesmo padrao da barra lateral) em TODO o app ---- */
        body, button, input, select, textarea { font-family: 'Google Sans Flex', 'Inter', system-ui, -apple-system, 'Segoe UI', sans-serif !important; }
        body { font-family: 'Google Sans Flex', 'Inter', system-ui, -apple-system, 'Segoe UI', sans-serif !important; font-size: 14px; letter-spacing: -0.003em; }
        .font-mono, .font-mono *, code, pre, kbd, samp { font-family: 'JetBrains Mono', ui-monospace, 'Cascadia Mono', monospace !important; }
        .font-sans { font-family: 'Google Sans Flex', 'Inter', system-ui, sans-serif !important; }
        .text-xs { font-size: 14px !important; line-height: 1.45 !important; }
        .text-sm { font-size: 15px !important; line-height: 1.5 !important; }
        .text-\[9px\], .text-\[8px\] { font-size: 11px !important; }
        .text-\[10px\] { font-size: 12px !important; }
        .text-\[11px\] { font-size: 12.5px !important; }
        button, input, select, textarea { font-family: inherit; }
        input, select, textarea { font-size: 14px; }
        h1, h2, h3, h4 { letter-spacing: -0.015em; }

        /* ---- Barra do Vault: nunca sobrepoe, em qualquer largura de janela ---- */
        .note-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; padding: 10px 16px; }
        .note-toolbar .nt-title { flex: 1 1 240px; min-width: 0; display: flex; align-items: center; gap: 8px; order: 1; }
        .note-toolbar .nt-title input { min-width: 0; }
        .note-toolbar .nt-actions { flex: 0 0 auto; order: 2; margin-left: auto; }
        .note-toolbar { container-type: inline-size; container-name: ntbar; }
        .note-toolbar .nt-format { flex: 1 1 auto; order: 3; min-width: 0; }
        .note-toolbar .nt-insert { flex: 0 1 auto; order: 4; min-width: 0; flex-wrap: wrap; }
        .nt-ib { display: inline-flex; align-items: center; gap: 6px; padding: 4px 8px; border-radius: 6px; color: #d3d3d3; white-space: nowrap; cursor: pointer; }
        .nt-ib:hover { color: #fff; }
        .nt-ins-label { font-size: 9px; font-weight: 700; text-transform: uppercase; letter-spacing: .08em; color: #6b7280; padding: 0 2px 0 6px; }
        .nt-cnt { font-size: 10px; font-family: 'JetBrains Mono', monospace; background: rgba(66,114,196,.25); color: #93b4ea; border-radius: 999px; padding: 0 6px; min-width: 16px; text-align: center; }
        @container ntbar (max-width: 1000px) { .nt-insert .lbl, .nt-insert .nt-ins-label { display: none; } }
        .nt-res { border-bottom: 1px solid #262626; background: #080808; padding: 6px clamp(12px, 3vw, 24px) 8px; flex-shrink: 0; }
        .nt-res.hidden { display: none; }
        .nt-res-head { display: flex; align-items: center; gap: 8px; font-size: 10px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: #8a8a8e; }
        .nt-res-head b { font-family: 'JetBrains Mono', monospace; color: #9ca3af; }
        .nt-res-btns { margin-left: auto; display: flex; gap: 4px; }
        .nt-res-btns button { font-size: 11px; font-weight: 600; text-transform: none; letter-spacing: 0; color: #9ca3af; padding: 2px 8px; border-radius: 6px; cursor: pointer; }
        .nt-res-btns button:hover { color: #fff; background: rgba(255,255,255,.07); }
        .nt-res-form { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
        .nt-res-form.hidden { display: none; }
        .nt-res-body { display: flex; flex-wrap: wrap; align-content: flex-start; gap: 6px; margin-top: 6px; min-height: 34px; max-height: min(32vh, 240px); overflow-y: auto; resize: vertical; }
        .nt-res-empty { color: #6b7280; font-size: 12px; font-style: italic; padding: 6px 2px; }
        .nt-chip { display: inline-flex; align-items: center; background: #111; border: 1px solid #262626; border-radius: 8px; max-width: 100%; }
        .nt-chip:hover { border-color: #3a3a3a; }
        .nt-chip-main { display: flex; align-items: center; gap: 6px; padding: 5px 4px 5px 9px; cursor: pointer; min-width: 0; color: #d3d3d3; font-size: 12px; }
        .nt-chip-main:hover { color: #fff; }
        .nt-chip-main i { color: #4272c4; font-size: 11px; flex-shrink: 0; }
        .nt-chip.file .nt-chip-main i { color: #fb7185; }
        .nt-chip-t { max-width: clamp(120px, 22vw, 280px); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .nt-chip-b { color: #6b7280; padding: 5px 6px; cursor: pointer; font-size: 10px; }
        .nt-chip-b:hover { color: #fff; }
        .nt-chip-b.del:hover { color: #fb7185; }
        .nt-chip.edit { padding: 4px; gap: 4px; flex-wrap: wrap; width: min(100%, 560px); }
        .nt-in { background: #050505; border: 1px solid #262626; border-radius: 6px; padding: 5px 8px; color: #e5e5e5; font-size: 12px; outline: none; min-width: 0; flex: 1 1 160px; }
        .nt-in:focus { border-color: #4272c4; }
        .nt-btn { background: #4272c4; color: #fff; border-radius: 6px; padding: 5px 12px; font-weight: 600; font-size: 12px; cursor: pointer; }
        .nt-btn:hover { background: #3b82f6; }
        .nt-btn.ghost { background: transparent; border: 1px solid #262626; color: #9ca3af; }
        .nt-btn.ghost:hover { color: #fff; background: rgba(255,255,255,.05); }
        .note-toolbar .nt-format button { white-space: nowrap; }
        .note-editor a { color:#6aa0ff; text-decoration:underline; text-underline-offset:2px; cursor:pointer; }
        .note-editor a:hover { color:#9cc0ff; }
        .note-editor { font-size: 15.5px !important; line-height: 1.75 !important; padding: 28px clamp(16px, 4vw, 48px) !important; overflow-wrap: anywhere; }
        .note-editor h1 { font-size: 1.9rem; letter-spacing: -0.02em; }
        .note-editor h2 { font-size: 1.45rem; letter-spacing: -0.015em; }
        .pane-tab { font-size: 13px !important; }
        textarea.step-edit { field-sizing: content; }

        ::-webkit-scrollbar { width: 5px; height: 5px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: #2a2a2a; border-radius: 4px; }
        ::-webkit-scrollbar-thumb:hover { background: #3a3a3a; }

        .note-editor:empty:before {
            content: attr(placeholder);
            color: #55555e;
            pointer-events: none;
            display: block;
        }
        .note-editor h1 { font-size: 1.75rem; font-weight: 700; margin-top: 1rem; margin-bottom: 0.5rem; color: #ffffff; border-bottom: 1px solid #262626; padding-bottom: 0.25rem; }
        .note-editor h2 { font-size: 1.35rem; font-weight: 600; margin-top: 0.75rem; margin-bottom: 0.35rem; color: #f0f0f3; }
        .note-editor ul { list-style-type: disc; margin-left: 1.5rem; margin-top: 0.3rem; margin-bottom: 0.3rem; }
        .note-editor ol { list-style-type: decimal; margin-left: 1.5rem; margin-top: 0.3rem; margin-bottom: 0.3rem; }
        .note-editor hr { border: 0; border-top: 1px solid #3a3a3a; margin: 1rem 0; }
        .note-editor blockquote { border-left: 3px solid #4272c4; padding-left: 0.75rem; color: #9b9b9b; font-style: italic; margin: 0.5rem 0; }
        .note-editor mark { background: rgba(234, 179, 8, 0.25); color: #fef08a; padding: 0.1rem 0.3rem; border-radius: 3px; }
        .note-editor code { font-family: 'JetBrains Mono', monospace; background: #141414; border: 1px solid #262626; padding: 0.1rem 0.4rem; border-radius: 4px; font-size: 0.88em; color: #e2e2e2; letter-spacing: 0; }
        .note-editor pre { font-family: 'JetBrains Mono', monospace; background: #0d0d0d; border: 1px solid #262626; border-radius: 8px; padding: 12px 14px; margin: 8px 0; font-size: 13px; line-height: 1.6; color: #e2e2e2; white-space: pre-wrap; overflow-wrap: anywhere; letter-spacing: 0; }
        .note-editor pre code { background: transparent; border: 0; padding: 0; font-size: inherit; border-radius: 0; }


        /* ---- Barra de aplicativos (direita) + painel lateral ---- */
        .nx-apprail { width: 48px; flex-shrink: 0; background: #0a0a0a; border-left: 1px solid #262626; display: flex; flex-direction: column; align-items: center; gap: 6px; padding: 10px 0; z-index: 25; }
        .nx-rail-grp { display: flex; flex-direction: column; align-items: center; gap: 6px; }
        .nx-rail-grp.hidden { display: none; }
        .nx-rail-sep { width: 22px; height: 1px; background: #262626; margin: 4px 0; }
        .nx-apprail button { position: relative; width: 36px; height: 36px; border-radius: 50%; color: #9ca3af; font-size: 15px; cursor: pointer; display: flex; align-items: center; justify-content: center; transition: background .15s, color .15s; }
        .nx-apprail button:hover { background: rgba(255,255,255,.08); color: #fff; }
        .nx-apprail button.on { background: rgba(66,114,196,.25); color: #fff; box-shadow: inset 0 0 0 1px rgba(66,114,196,.55); }
        .nx-apprail button::after { content: attr(data-tip); position: absolute; right: calc(100% + 8px); top: 50%; transform: translateY(-50%); background: #1f1f1f; border: 1px solid #333; color: #fff; font-size: 11px; font-weight: 600; padding: 4px 9px; border-radius: 6px; white-space: nowrap; opacity: 0; pointer-events: none; transition: opacity .12s; z-index: 50; }
        .nx-apprail button:hover::after { opacity: 1; }
        .nx-rbc { position: absolute; top: -2px; right: -2px; min-width: 15px; height: 15px; border-radius: 999px; background: #4272c4; color: #fff; font-size: 9px; line-height: 15px; text-align: center; padding: 0 4px; font-style: normal; }
        .nx-rbc:empty, .nx-rbc[data-z="1"] { display: none; }
        .nx-sidepanel { position: fixed; right: 58px; top: 56px; width: 340px; max-width: calc(100vw - 80px); max-height: calc(100vh - 72px); background: #101010; border: 1px solid #2a2a2a; border-radius: 12px; box-shadow: 0 14px 40px rgba(0,0,0,.65); display: flex; flex-direction: column; z-index: 190; animation: nxToastIn .25s cubic-bezier(.2,.8,.2,1) both; }
        .nx-sidepanel.hidden { display: none; }
        .nx-sp-head { height: 42px; flex-shrink: 0; display: flex; align-items: center; justify-content: space-between; padding: 0 8px 0 14px; border-bottom: 1px solid #222; font-size: 13px; font-weight: 700; color: #fff; }
        .nx-sp-head button { color: #6b7280; padding: 4px 6px; border-radius: 6px; cursor: pointer; }
        .nx-sp-head button:hover { color: #fff; background: rgba(255,255,255,.08); }
        .nx-sp-body { overflow-y: auto; padding: 12px 14px 14px; min-height: 0; }
        .nx-sec { display: none; flex-direction: column; gap: 10px; }
        .nx-sec.on { display: flex; }
        .nx-lbl { font-size: 10px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: #6b7280; margin-top: 4px; }
        .nx-grid { display: grid; grid-template-columns: repeat(6, 1fr); gap: 4px; }
        .nx-grid button { height: 34px; border-radius: 7px; background: #141414; border: 1px solid #222; color: #d3d3d3; cursor: pointer; font-size: 13px; }
        .nx-grid button:hover { background: #1f1f1f; color: #fff; border-color: #333; }
        .nx-cores { display: flex; gap: 8px; flex-wrap: wrap; }
        .nx-cores button { width: 26px; height: 26px; border-radius: 50%; border: 2px solid #262626; cursor: pointer; }
        .nx-cores button:hover { border-color: #fff; }
        .nx-cor-off { background: transparent; color: #6b7280; font-size: 11px; }
        .nx-wide { display: flex; align-items: center; justify-content: center; gap: 7px; width: 100%; padding: 7px 10px; border-radius: 8px; background: #141414; border: 1px solid #262626; color: #d3d3d3; font-size: 12px; font-weight: 600; cursor: pointer; }
        .nx-wide:hover { background: #1c1c1c; color: #fff; border-color: #3a3a3a; }
        .nx-primary { background: #4272c4; border-color: #4272c4; color: #fff; }
        .nx-primary:hover { background: #5282d4; border-color: #5282d4; }
        .nx-danger { color: #fb7185; }
        .nx-row2 { display: flex; gap: 6px; }
        .nx-row2 > * { flex: 1; min-width: 0; }
        .nx-in { width: 100%; background: #050505; border: 1px solid #262626; border-radius: 7px; padding: 6px 9px; color: #e5e5e5; font-size: 12px; outline: none; }
        .nx-in:focus { border-color: #4272c4; }
        .nx-tip { font-size: 11px; color: #7c7c80; line-height: 1.55; }
        .nx-tip b { color: #b5b5b9; }
        .nx-empty { font-size: 12px; color: #6b7280; font-style: italic; padding: 4px 2px; }
        .nx-empty.hidden { display: none; }
        .nx-list { display: flex; flex-direction: column; gap: 4px; }
        .nx-item { display: flex; align-items: center; gap: 8px; padding: 7px 8px; border-radius: 8px; background: #101010; border: 1px solid #1f1f1f; cursor: pointer; font-size: 12px; color: #d3d3d3; }
        .nx-item:hover { border-color: #333; background: #151515; }
        .nx-item i { color: #7aa7f0; width: 14px; text-align: center; flex-shrink: 0; }
        .nx-item .t { flex: 1; min-width: 0; overflow-wrap: anywhere; }
        .nx-item .s { font-size: 10px; color: #7c7c80; display: block; margin-top: 1px; }
        .nx-item.done .t { text-decoration: line-through; color: #6b7280; }
        .nx-item .acts { display: flex; gap: 4px; flex-shrink: 0; }
        .nx-item .acts button { font-size: 11px; padding: 3px 8px; border-radius: 6px; background: #1a1a1a; border: 1px solid #2a2a2a; color: #d3d3d3; cursor: pointer; }
        .nx-item .acts button:hover { color: #fff; border-color: #4272c4; }
        .nx-item .acts button.del:hover { border-color: #fb7185; color: #fb7185; }
        .nx-tpl-form { display: flex; flex-direction: column; gap: 6px; padding: 8px; margin-top: -2px; border: 1px dashed #2a2a2a; border-radius: 8px; }
        .nx-tpl-ed { display: flex; flex-direction: column; gap: 8px; padding: 10px; border: 1px solid #262626; border-radius: 10px; background: #0c0c0c; }
        .nx-seg { display: flex; gap: 4px; padding: 3px; background: #050505; border: 1px solid #222; border-radius: 8px; }
        .nx-seg button { flex: 1; display: flex; align-items: center; justify-content: center; gap: 6px; padding: 5px 8px; border-radius: 6px; border: 0; background: transparent; color: #8b8b90; font-size: 12px; font-weight: 600; cursor: pointer; }
        .nx-seg button:hover { color: #fff; }
        .nx-seg button.on { background: #1c1c1c; color: #fff; }
        .nx-tpl-rows { display: flex; flex-direction: column; gap: 6px; }
        .nx-tpl-row { display: flex; flex-direction: column; gap: 5px; padding: 7px; border: 1px solid #1f1f1f; border-radius: 8px; background: #101010; }
        .nx-tpl-meta { display: flex; gap: 6px; align-items: center; }
        .nx-tpl-meta label { display: flex; align-items: center; gap: 5px; font-size: 11px; color: #7c7c80; flex-shrink: 0; }
        .nx-tpl-meta label .nx-in { width: 58px; }
        .nx-tpl-meta select { flex: 1; min-width: 0; }
        .nx-tpl-meta .del { flex-shrink: 0; width: 28px; height: 28px; border-radius: 7px; background: #141414; border: 1px solid #262626; color: #8b8b90; cursor: pointer; }
        .nx-tpl-meta .del:hover { color: #fb7185; border-color: #fb7185; }
        .nx-tpl-steps { font-size: 11px !important; }
        .nx-chk { display: flex; align-items: center; gap: 7px; font-size: 12px; color: #b5b5b9; cursor: pointer; }
        .nx-chk input { accent-color: #4272c4; }
        textarea.nx-in { resize: vertical; line-height: 1.5; font-family: inherit; }
        .nx-chips { display: flex; flex-wrap: wrap; gap: 5px; min-height: 4px; }
        .nx-chip { font-size: 11px; padding: 2px 8px; border-radius: 999px; background: rgba(66,114,196,.14); border: 1px solid rgba(66,114,196,.3); color: #a9c6f7; }
        /* ---- Central de prazos (popup) ---- */
        .nx-notif { position: fixed; top: 52px; right: 120px; width: 340px; max-width: calc(100vw - 24px); max-height: calc(100vh - 70px); background: #101010; border: 1px solid #2a2a2a; border-radius: 12px; box-shadow: 0 14px 40px rgba(0,0,0,.65); z-index: 200; display: flex; flex-direction: column; animation: nxToastIn .22s cubic-bezier(.2,.8,.2,1) both; }
        .nx-notif.hidden { display: none; }
        .nx-notif-head { display: flex; justify-content: space-between; align-items: center; padding: 14px 16px 10px; font-size: 13px; font-weight: 700; color: #fff; }
        .nx-notif-count { color: #7aa7f0; font-weight: 700; font-size: 13px; }
        .nx-notif-list { overflow-y: auto; padding: 0 8px 8px; display: flex; flex-direction: column; gap: 2px; min-height: 0; }
        .nx-ni { display: flex; align-items: flex-start; gap: 11px; padding: 9px 10px; border-radius: 9px; cursor: pointer; }
        .nx-ni:hover { background: #181818; }
        .nx-ni.atr { background: rgba(244,63,94,.10); }
        .nx-ni.atr:hover { background: rgba(244,63,94,.17); }
        .nx-ni .ic { width: 16px; text-align: center; margin-top: 2px; font-size: 14px; flex-shrink: 0; }
        .nx-ni.atr .ic { color: #f43f5e; }
        .nx-ni.hoje .ic { color: #f59e0b; }
        .nx-ni.prox .ic { color: #60a5fa; }
        .nx-ni .tx { flex: 1; min-width: 0; }
        .nx-ni .tt { font-size: 13px; color: #e5e5e5; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .nx-ni .st { font-size: 11px; color: #8b8b90; margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .nx-ni.atr .st { color: #fda4af; }
        .nx-ni .ck { opacity: 0; flex-shrink: 0; width: 22px; height: 22px; border-radius: 50%; border: 1px solid #3a3a3a; background: transparent; color: #9ca3af; font-size: 9px; cursor: pointer; transition: opacity .15s; }
        .nx-ni:hover .ck { opacity: 1; }
        .nx-ni .ck:hover { border-color: #10b981; color: #10b981; }
        .nx-notif-empty { display: flex; flex-direction: column; align-items: center; gap: 4px; padding: 22px 10px 26px; font-size: 12px; color: #6b7280; text-align: center; }
        .nx-notif-empty i { font-size: 20px; color: rgba(52,211,153,.6); margin-bottom: 4px; }
        .nx-notif-empty b { color: #d3d3d3; font-weight: 600; }
        .nx-notif-foot { display: flex; justify-content: space-between; border-top: 1px solid #1f1f1f; padding: 6px 8px; }
        .nx-notif-foot button { font-size: 11px; color: #8b8b90; background: none; border: 0; padding: 5px 8px; border-radius: 6px; cursor: pointer; display: flex; gap: 6px; align-items: center; }
        .nx-notif-foot button:hover { color: #fff; background: #181818; }

        /* ---- Detalhes da tarefa ---- */
        .nx-dt { background: #0a0a0a; border-left: 1px solid #1f1f1f; }
        #taskDetailDrawer { flex: 0 1 384px; min-width: 264px; }
        #taskDetailPopover { inset: auto; margin: 0; padding: 0; width: 360px; max-width: calc(100vw - 24px);
            color: inherit; display: none; overflow: hidden; animation: nxFade .15s ease-out; }
        #taskDetailPopover:popover-open { display: flex; }
        #taskDetailPopover #taskDetailDrawer { flex: 1 1 auto; min-width: 0; min-height: 0; height: auto;
            background: transparent; border: 0; animation: none; }
        #taskDetailPopover .nx-dt-top { flex-shrink: 0; min-height: 42px; padding: 0 8px 0 14px; border-bottom: 1px solid #222; }
        #taskDetailPopover .nx-dt-kicker { color: #fff; font-weight: 700; font-size: 13px; }
        #taskDetailPopover .nx-dt-body { padding-top: 12px; }
        .nx-dt-trigger { text-align: left; cursor: pointer; }
        .nx-dt-trigger:focus-visible { outline: 1px solid #7aa7f0; outline-offset: -1px; }
        .nx-dt select option { background: #0f0f0f; color: #e5e5e5; }
        .nx-dt-top { display: flex; justify-content: space-between; align-items: center; padding: 14px 16px 4px; }
        .nx-dt-kicker { font-size: 11px; color: #8b8b90; display: flex; gap: 7px; align-items: center; }
        .nx-dt-kicker i { color: #7aa7f0; }
        .nx-dt-x { color: #6b7280; background: none; border: 0; cursor: pointer; padding: 5px 7px; border-radius: 6px; }
        .nx-dt-x:hover { color: #fff; background: #181818; }
        .nx-dt-body { padding: 4px 16px 16px; font-size: 12px; }
        .nx-dt-title { width: 100%; background: transparent; border: 1px solid transparent; border-radius: 6px; resize: none; overflow: hidden; font-size: 19px; font-weight: 700; color: #fff; line-height: 1.3; outline: none; padding: 2px 4px; margin: 0 -4px 6px; font-family: inherit; display: block; }
        .nx-dt-title:focus { border-color: #262626; background: #0f0f0f; }
        .nx-dt-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; min-height: 34px; }
        .nx-dt-row .k { display: flex; align-items: center; gap: 10px; color: #8b8b90; flex-shrink: 0; }
        .nx-dt-row .k i { width: 14px; text-align: center; color: #6b7280; }
        .nx-dt-row .v { min-width: 0; display: flex; justify-content: flex-end; align-items: center; }
        .nx-dt-chip { display: inline-flex; align-items: center; gap: 6px; padding: 2px 3px 2px 9px; border-radius: 6px; border: 1px solid #262626; background: #141414; color: #d3d3d3; max-width: 100%; }
        .nx-dt-chip select { background: transparent; border: 0; color: inherit; font-size: 12px; outline: none; cursor: pointer; max-width: 170px; text-overflow: ellipsis; font-family: inherit; padding: 1px 0; }
        .nx-dt-chip .dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; }
        .nx-dt-chip.proj { background: rgba(66,114,196,.12); border-color: rgba(66,114,196,.32); color: #a9c6f7; }
        .nx-dt-chip.proj.vazio { background: #141414; border-color: #262626; color: #8b8b90; }
        .nx-dt-chip.proj.vazio .dot { display: none; }
        .nx-dt-chip.cat { background: rgba(245,158,11,.12); border-color: rgba(245,158,11,.32); color: #fbbf24; }
        .nx-dt-chip.prio[data-p="Urgente"] { background: rgba(244,63,94,.12); border-color: rgba(244,63,94,.32); color: #fb7185; }
        .nx-dt-chip.prio[data-p="Alta"] { background: rgba(245,158,11,.12); border-color: rgba(245,158,11,.32); color: #fbbf24; }
        .nx-dt-chip.prio[data-p="Média"] { background: rgba(56,189,248,.10); border-color: rgba(56,189,248,.28); color: #7dd3fc; }
        .nx-dt-date { background: transparent; border: 1px solid transparent; border-radius: 6px; color: #d3d3d3; font-size: 12px; padding: 2px 6px; color-scheme: dark; outline: none; font-family: inherit; }
        .nx-dt-date:hover, .nx-dt-date:focus { border-color: #262626; }
        .nx-dt-date.atr, .nx-dt-date.hoje { color: #f87171; font-weight: 600; }
        .nx-dt-date.amanha { color: #fbbf24; }
        .nx-dt-sel { background: #141414; border: 1px solid #262626; border-radius: 6px; color: #d3d3d3; font-size: 12px; padding: 3px 6px; outline: none; cursor: pointer; font-family: inherit; }
        .nx-dt .nx-rec-row { justify-content: flex-end; }
        .nx-dt-myday { display: inline-flex; align-items: center; gap: 7px; padding: 3px 9px; border-radius: 6px; border: 1px solid #262626; background: #141414; cursor: pointer; }
        .nx-dt-myday:hover { border-color: rgba(245,158,11,.45); }
        .nx-dt-myday #detailMyDayLabel { display: none; }
        .nx-dt-sec { border-top: 1px solid #1a1a1a; padding-top: 8px; margin-top: 10px; }
        .nx-dt-pct { color: #fff; font-weight: 700; font-size: 12px; }
        .nx-dt-mute { color: #8b8b90; font-size: 12px; }
        .nx-dt-range { -webkit-appearance: none; appearance: none; width: 100%; height: 6px; border-radius: 999px; margin: 4px 0 6px; cursor: pointer; background: linear-gradient(90deg, #4272c4, #8b5cf6) 0 0 / var(--p, 0%) 100% no-repeat, #1f1f1f; }
        .nx-dt-range::-webkit-slider-thumb { -webkit-appearance: none; width: 13px; height: 13px; border-radius: 50%; background: #fff; box-shadow: 0 0 0 3px rgba(66,114,196,.35); opacity: 0; transition: opacity .15s; }
        .nx-dt-range:hover::-webkit-slider-thumb, .nx-dt-range:active::-webkit-slider-thumb { opacity: 1; }
        .nx-dt-steps { display: flex; flex-direction: column; }
        .nx-dt-step { display: flex; align-items: flex-start; gap: 10px; padding: 4px 0; }
        .nx-dt-step .cb { width: 16px; height: 16px; margin-top: 3px; border-radius: 4px; border: 1.5px solid #4b5563; display: flex; align-items: center; justify-content: center; font-size: 9px; color: #fff; flex-shrink: 0; cursor: pointer; background: transparent; transition: background .15s, border-color .15s; }
        .nx-dt-step .cb:hover { border-color: #7aa7f0; }
        .nx-dt-step.ok .cb { background: #4272c4; border-color: #4272c4; }
        .nx-dt-step textarea { flex: 1; min-width: 0; resize: none; overflow: hidden; background: transparent; border: 1px solid transparent; border-radius: 5px; padding: 1px 4px; color: #e5e5e5; font-size: 13px; line-height: 1.45; outline: none; font-family: inherit; }
        .nx-dt-step textarea:hover { border-color: #1f1f1f; }
        .nx-dt-step textarea:focus { border-color: #2a2a2a; background: #111; }
        .nx-dt-step.ok textarea { text-decoration: line-through; color: #6b7280; }
        .nx-dt-step .rm { opacity: 0; color: #6b7280; background: none; border: 0; cursor: pointer; padding: 3px 4px; margin-top: 1px; }
        .nx-dt-step:hover .rm { opacity: 1; }
        .nx-dt-step .rm:hover { color: #fb7185; }
        .nx-dt-add, .nx-vt-add { display: flex; align-items: center; gap: 9px; padding: 8px 11px; border: 1px solid #262626; border-radius: 9px; background: #0d0d0d; }
        .nx-dt-add { margin-top: 6px; }
        .nx-dt-add:focus-within, .nx-vt-add:focus-within { border-color: #4272c4; }
        .nx-dt-add i, .nx-vt-add i { color: #8b8b90; font-size: 11px; }
        .nx-dt-add input, .nx-vt-add input { flex: 1; min-width: 0; background: transparent; border: 0; outline: none; color: #e5e5e5; font-size: 13px; font-family: inherit; }
        .nx-dt-add input::placeholder, .nx-vt-add input::placeholder { color: #6b7280; }
        .nx-dt-link { font-size: 11px; color: #7aa7f0; background: none; border: 0; cursor: pointer; display: flex; align-items: center; gap: 5px; padding: 4px 6px; border-radius: 6px; }
        .nx-dt-link:hover { color: #fff; background: #181818; }
        .nx-dt-notes { display: flex; gap: 10px; align-items: flex-start; }
        .nx-dt-notes > i { color: #6b7280; margin-top: 4px; width: 14px; text-align: center; }
        .nx-dt-notes textarea { flex: 1; background: transparent; border: 1px solid transparent; border-radius: 6px; outline: none; resize: none; overflow: hidden; color: #d3d3d3; font-size: 12px; line-height: 1.55; min-height: 44px; padding: 2px 4px; font-family: inherit; }
        .nx-dt-notes textarea:focus { border-color: #262626; background: #0f0f0f; }
        .nx-dt-notes textarea::placeholder { color: #6b7280; }
        .nx-dt-foot { display: flex; justify-content: space-between; align-items: center; border-top: 1px solid #1a1a1a; padding-top: 10px; margin-top: 12px; }
        .nx-dt-foot button { font-size: 11px; color: #fb7185; background: none; border: 0; cursor: pointer; display: flex; align-items: center; gap: 6px; padding: 5px 7px; border-radius: 6px; }
        .nx-dt-foot button:hover { background: rgba(244,63,94,.1); }

        /* ---- Split: aba Tarefas ao lado do Vault ---- */
        #main-tasks-view.nx-split-tasks { flex: 1 1 50%; min-width: 320px; transition: none !important; }   /* transition-all atrasava a divisoria */
        #main-notepad-view.nx-split-vault { min-width: 320px; }
        .nx-split-handle { flex: 0 0 7px; margin: 0 -3px; cursor: col-resize; position: relative; z-index: 6; display: none; }
        .nx-split-handle.on { display: block; }
        .nx-split-handle::after { content: ''; position: absolute; top: 0; bottom: 0; left: 3px; width: 1px; background: #1f1f1f; transition: background .15s, width .15s, left .15s; }
        .nx-split-handle:hover::after, .nx-split-handle.arrastando::after { background: #4272c4; width: 3px; left: 2px; }
        body.nx-redim, body.nx-redim * { cursor: col-resize !important; user-select: none !important; }
        #main-notepad-view.nx-split-vault { flex: 1 1 50%; }
        #main-tasks-view.nx-split-tasks #kanban-view-container { grid-template-columns: repeat(2, minmax(0, 1fr)); }
        .nx-split-only { display: none !important; }
        #main-tasks-view.nx-split-tasks .nx-split-only { display: inline-flex !important; }
        .nx-split-sel { background: #0a0a0a; border: 1px solid #262626; border-radius: 6px; color: #d3d3d3; font-size: 12px; padding: 4px 8px; outline: none; cursor: pointer; max-width: 180px; font-family: inherit; }
        .nx-split-sel:hover { border-color: #3a3a3a; }
        .nx-split-sel option { background: #0f0f0f; }
        .nx-split-x { align-items: center; justify-content: center; width: 28px; height: 28px; border-radius: 6px; background: none; border: 0; color: #6b7280; cursor: pointer; }
        .nx-split-x:hover { color: #fff; background: #151515; }
        .notion-btn.nx-on { color: #7aa7f0 !important; background: rgba(66,114,196,.14); }

        /* ---- Motion ao concluir ---- */
        .nx-burst { position: fixed; width: 0; height: 0; z-index: 9999; pointer-events: none; }
        .nx-burst .ring { position: absolute; left: -10px; top: -10px; width: 20px; height: 20px; border-radius: 50%; border: 2px solid #34d399; animation: nxRing .6s ease-out forwards; }
        .nx-burst .chk { position: absolute; left: -10px; top: -10px; width: 20px; height: 20px; border-radius: 50%; background: #10b981; color: #fff; display: flex; align-items: center; justify-content: center; font-size: 10px; animation: nxChk .62s cubic-bezier(.34,1.56,.64,1) forwards; }
        .nx-burst .pt { position: absolute; left: -2.5px; top: -2.5px; width: 5px; height: 5px; border-radius: 50%; animation: nxPart .62s cubic-bezier(.2,.8,.2,1) forwards; }
        @keyframes nxRing { from { transform: scale(.6); opacity: 1; } to { transform: scale(2.6); opacity: 0; } }
        @keyframes nxChk { 0% { transform: scale(.3); opacity: 0; } 40% { transform: scale(1.25); opacity: 1; } 70% { transform: scale(1); opacity: 1; } 100% { transform: scale(1); opacity: 0; } }
        @keyframes nxPart { 0% { transform: translate(0, 0) scale(1); opacity: 1; } 100% { transform: translate(var(--x), var(--y)) scale(.2); opacity: 0; } }
        .nx-concluindo { animation: nxConcl .48s cubic-bezier(.4,0,.2,1) forwards; }
        .nx-concluindo .tt, .nx-concluindo span.truncate, .nx-concluindo span.leading-snug, .nx-concluindo .nx-tb-tt { text-decoration: line-through; color: #6b7280 !important; transition: color .2s; }
        .nx-concluindo button.rounded-full, .nx-concluindo .nx-vt-ck { background: #10b981 !important; border-color: #10b981 !important; }
        @keyframes nxConcl { 0% { } 30% { background-color: rgba(16,185,129,.10); } 100% { opacity: .35; transform: translateX(10px); background-color: rgba(16,185,129,.05); } }
        @media (prefers-reduced-motion: reduce) { .nx-burst, .nx-concluindo { animation: none !important; } }
        /* ---- Kanban: arrastar entre colunas ---- */
        .nx-kb-col { transition: border-color .15s, background-color .15s; }
        .nx-kb-col.nx-kb-over { border-color: #4272c4 !important; background-color: rgba(66,114,196,.07) !important; }
        .nx-kb-card { cursor: grab; }
        .nx-kb-card:active { cursor: grabbing; }
        .nx-kb-card.nx-kb-drag { opacity: .35; transform: scale(.98); }
        .nx-kb-card.nx-kb-novo { animation: nxKbIn .35s cubic-bezier(.2,.8,.2,1) both; }
        @keyframes nxKbIn { from { opacity: 0; transform: translateY(-6px) scale(.98); } to { opacity: 1; transform: none; } }
        .nx-res-side .nt-res-head { display: none; }
        .nx-res-side .nt-res-body { resize: none !important; max-height: none !important; overflow: visible !important; }
        .nx-res-side { margin: 0 !important; border: 0 !important; padding: 0 !important; background: transparent !important; }
        .nx-res-side .nt-res-body { display: flex; flex-direction: column; gap: 6px; }
        .nx-res-side .nt-chip { max-width: 100%; }
        .nx-res-side .nt-res-form { flex-direction: column; }
        .nx-rec-row { display: flex; gap: 6px; align-items: center; }
        .nx-rec-row select { flex: 1; }
        .nx-rec-int { display: flex; align-items: center; gap: 4px; font-size: 11px; color: #8a8a8e; white-space: nowrap; }
        .nx-rec-int input { width: 52px; }
        .nx-rec-int.hidden { display: none; }
        /* Mencoes no texto: [[pagina]] e @tarefa */
        .note-editor a[href^="#nx-note:"], .note-editor a[href^="#nx-task:"] { text-decoration: none; padding: 0 6px; border-radius: 6px; border: 1px solid rgba(66,114,196,.35); background: rgba(66,114,196,.14); color: #a9c6f7; white-space: nowrap; }
        .note-editor a[href^="#nx-task:"] { border-color: rgba(52,211,153,.35); background: rgba(52,211,153,.1); color: #86efac; }
        .note-editor a[href^="#nx-note:"]::before { content: "\f15b"; font-family: "Font Awesome 6 Free"; font-weight: 400; font-size: .78em; margin-right: 5px; }
        #nx-men { position: fixed; z-index: 9500; width: 300px; max-height: 280px; overflow-y: auto; background: #121212; border: 1px solid #2f2f2f; border-radius: 10px; box-shadow: 0 14px 40px rgba(0,0,0,.6); padding: 4px; display: none; }
        #nx-men .h { font-size: 10px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: #6b7280; padding: 6px 8px 4px; }
        #nx-men .o { display: flex; align-items: center; gap: 8px; padding: 7px 8px; border-radius: 7px; font-size: 12.5px; color: #d3d3d3; cursor: pointer; }
        #nx-men .o i { width: 14px; text-align: center; color: #7aa7f0; }
        #nx-men .o.sel, #nx-men .o:hover { background: rgba(66,114,196,.2); color: #fff; }
        #nx-men .o .t { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        /* Linha do tempo */
        .nx-tl-modal { position: fixed; inset: 0; z-index: 65; background: rgba(0,0,0,.7); display: flex; align-items: center; justify-content: center; padding: 24px; }
        .nx-tl-modal.hidden { display: none; }
        .nx-tl-box { width: 100%; max-width: 1400px; height: 100%; max-height: 860px; background: #0a0a0a; border: 1px solid #262626; border-radius: 12px; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 20px 60px rgba(0,0,0,.6); }
        .nx-tl-head { display: flex; align-items: center; gap: 12px; padding: 10px 14px; border-bottom: 1px solid #262626; background: #111; }
        .nx-tl-title { font-size: 14px; font-weight: 700; color: #fff; display: flex; align-items: center; gap: 8px; }
        .nx-tl-title i { color: #7aa7f0; }
        .nx-tl-head select { width: 240px; }
        .nx-tl-chk { font-size: 12px; color: #a3a3a3; display: flex; align-items: center; gap: 6px; cursor: pointer; }
        .nx-tl-zoom { margin-left: auto; display: flex; gap: 4px; }
        .nx-tl-zoom button { padding: 4px 9px; border-radius: 6px; background: #1a1a1a; border: 1px solid #2a2a2a; color: #d3d3d3; font-size: 12px; cursor: pointer; }
        .nx-tl-zoom button:hover { color: #fff; border-color: #4272c4; }
        .nx-tl-x { color: #6b7280; padding: 4px 8px; border-radius: 6px; cursor: pointer; }
        .nx-tl-x:hover { color: #fff; background: rgba(255,255,255,.08); }
        .nx-tl-body { flex: 1; overflow: auto; position: relative; }
        .nx-tl-foot { padding: 6px 14px; border-top: 1px solid #262626; font-size: 11px; color: #7c7c80; }
        .tl-grid { position: relative; }
        .tl-row { display: flex; height: 32px; border-bottom: 1px solid #161616; }
        .tl-row.grp { height: 28px; background: #0f0f0f; }
        .tl-lab { position: sticky; left: 0; z-index: 3; width: 260px; flex-shrink: 0; background: #0a0a0a; border-right: 1px solid #262626; display: flex; align-items: center; gap: 6px; padding: 0 10px; font-size: 12px; color: #d3d3d3; cursor: pointer; overflow: hidden; }
        .tl-lab span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .tl-lab:hover { color: #fff; }
        .tl-row.grp .tl-lab { background: #0f0f0f; font-weight: 700; color: #fff; cursor: default; font-size: 11px; text-transform: uppercase; letter-spacing: .06em; }
        .tl-track { position: relative; flex-shrink: 0; }
        .tl-head { position: sticky; top: 0; z-index: 4; background: #0d0d0d; height: 44px; border-bottom: 1px solid #262626; }
        .tl-head .tl-lab { background: #0d0d0d; font-size: 11px; color: #7c7c80; cursor: default; }
        .tl-day { position: absolute; top: 0; bottom: 0; border-left: 1px solid #141414; }
        .tl-day.fds { background: rgba(255,255,255,.02); }
        .tl-dn { position: absolute; bottom: 4px; font-size: 10px; color: #6b7280; text-align: center; }
        .tl-dn.hj { color: #7aa7f0; font-weight: 700; }
        .tl-mes { position: absolute; top: 4px; font-size: 11px; font-weight: 700; color: #a3a3a3; white-space: nowrap; }
        .tl-hoje { position: absolute; top: 0; bottom: 0; width: 2px; background: #4272c4; opacity: .8; z-index: 1; }
        .tl-bar { position: absolute; top: 7px; height: 18px; border-radius: 5px; background: #4272c4; color: #fff; font-size: 10px; line-height: 18px; padding: 0 6px; white-space: nowrap; overflow: hidden; cursor: ew-resize; z-index: 2; box-shadow: 0 1px 4px rgba(0,0,0,.4); user-select: none; }
        .tl-bar.atr { background: #e11d48; }
        .tl-bar.ok { background: #059669; opacity: .6; }
        .tl-bar.drag { outline: 2px solid #fff; }
        /* ---- Menu lateral recolhivel (so icones, continua clicavel) ---- */
        #nx-sidebar { transition: width .22s cubic-bezier(.2,.8,.2,1); overflow: hidden; }
        #nx-sidebar.sb-collapsed { width: 56px; }
        .sb-collapsed span, .sb-collapsed input, .sb-collapsed .sb-section { display: none !important; }
        /* Recolhido: arvore do Vault vira uma coluna plana so de icones (todas as notas e subnotas) */
        .nx-rail { display: none; }
        .sb-collapsed #notepad-tree-container { display: none; }
        .sb-collapsed .nx-rail { display: flex; flex-direction: column; align-items: center; gap: 3px; overflow-y: auto; flex: 1; padding: 2px 0; }
        .nx-rb { width: 32px; height: 32px; border-radius: 8px; display: flex; align-items: center; justify-content: center; flex-shrink: 0; color: #38bdf8; font-size: 13px; transition: background .15s; cursor: pointer; }
        .nx-rb.sub { width: 26px; height: 26px; font-size: 11px; }
        .nx-rb:hover { background: rgba(255,255,255,.08); }
        .nx-rb.on { background: rgba(66,114,196,.28); box-shadow: inset 0 0 0 1px rgba(66,114,196,.55); }
        .nx-corbtn { width: 24px; height: 24px; border-radius: 999px; border: 2px solid transparent; box-shadow: inset 0 0 0 1px rgba(255,255,255,.25); cursor: pointer; transition: transform .12s; }
        .nx-corbtn:hover { transform: scale(1.12); }
        .nx-corbtn.on { border-color: #4272c4; }
        .sb-collapsed .p-3 { padding: 8px 6px; }
        .sb-collapsed #sidebar-tasks-panel, .sb-collapsed #sidebar-notepad-panel { padding: 8px 6px; }
        .sb-collapsed .sb-top { justify-content: center; }
        .sb-collapsed .grid { grid-template-columns: 1fr; }
        .sb-collapsed .seg-tab { font-size: 0; padding: 8px 0; }
        .sb-collapsed .seg-tab i { font-size: 14px; }
        .sb-collapsed .nav-btn { justify-content: center; padding-left: 0; padding-right: 0; }
        .sb-collapsed .nav-btn i { font-size: 14px; }
        .sb-collapsed #sb-search { height: 32px; cursor: pointer; }
        .sb-collapsed #sb-search i { left: 50%; transform: translate(-50%, -50%); font-size: 14px; color: #9ca3af; }
        .sb-collapsed #sidebar-categories button:not(.nav-btn), .sb-collapsed #sidebar-projects button:not(.nav-btn) { display: none; }
        .sb-collapsed #sidebar-projects .group > div:last-child, .sb-collapsed .group > .hidden { display: none !important; }
        .sb-collapsed #notepad-tree-container .note-children,
        .sb-collapsed .note-toggle, .sb-collapsed .note-toggle-vazio,
        .sb-collapsed #notepad-tree-container button[title="Selecionar nota"] { display: none; }
        .sb-collapsed .note-row-wrap .group { justify-content: center; padding: 6px 0; }
        .sb-collapsed .note-row-wrap .group > div { justify-content: center; flex: 0 0 auto; }
        .sb-collapsed .note-node::before, .sb-collapsed .note-node::after,
        .sb-collapsed .note-row-wrap::before, .sb-collapsed .note-row-wrap::after { display: none; }
        .sb-collapsed hr { margin: 6px 4px; }


        /* ---- Quadro de tarefas no Vault ---- */
        .nx-taskblock { background:#121212; border:1px solid #262626; border-radius:10px; padding:10px 12px; margin:14px 0; user-select:none; font-size:12px; color:#d3d3d3; }
        .nx-tb-head { display:flex; align-items:center; gap:8px; margin-bottom:8px; font-size:10px; font-weight:700; letter-spacing:.1em; text-transform:uppercase; color:#8a8a8e; }
        .nx-tb-head b { margin-left:auto; font-family:'JetBrains Mono',monospace; color:#9ca3af; }
        .nx-tb-row { display:flex; align-items:center; gap:8px; padding:5px 4px; border-radius:6px; }
        .nx-tb-row:hover { background:rgba(255,255,255,.04); }
        .nx-tb-check { width:16px; height:16px; border-radius:4px; border:1px solid #52525b; display:flex; align-items:center; justify-content:center; flex-shrink:0; color:#fff; font-size:9px; cursor:pointer; }
        .nx-tb-check:hover { border-color:#4272c4; }
        .nx-tb-row.done .nx-tb-check { background:#059669; border-color:#059669; }
        .nx-tb-title { flex:1; min-width:0; cursor:pointer; overflow-wrap:anywhere; }
        .nx-tb-row.done .nx-tb-title { text-decoration:line-through; color:#6b7280; }
        .nx-tb-act { color:#6b7280; padding:2px 5px; border-radius:5px; cursor:pointer; font-size:11px; opacity:0; }
        .nx-tb-row:hover .nx-tb-act { opacity:1; }
        .nx-tb-act:hover { color:#fff; background:rgba(255,255,255,.08); }
        .nx-tb-act.del:hover { color:#fb7185; }
        .nx-tb-empty { color:#6b7280; font-style:italic; padding:4px; }
        .nx-tb-add { display:flex; gap:6px; margin-top:8px; }
        .nx-tb-input, .nx-tb-edit { flex:1; min-width:0; background:#050505; border:1px solid #262626; border-radius:6px; padding:5px 8px; color:#e5e5e5; font-size:12px; outline:none; }
        .nx-tb-input:focus, .nx-tb-edit:focus { border-color:#4272c4; }
        .nx-tb-addbtn { background:#4272c4; color:#fff; border-radius:6px; padding:0 12px; font-weight:600; cursor:pointer; }

        .nx-tb-grip { cursor:grab; color:#52525b; padding:0 4px; }
        .nx-tb-grip:hover { color:#d3d3d3; }
        .nx-taskblock.nx-dragging { opacity:.5; }
        .nx-drop-line { position:fixed; z-index:9500; height:2px; background:#4272c4; border-radius:2px; display:none; pointer-events:none; box-shadow:0 0 8px #4272c4; }
        .nx-tb-mv { color:#6b7280; padding:2px 6px; border-radius:5px; cursor:pointer; font-size:10px; }
        .nx-tb-mv:hover { color:#fff; background:rgba(255,255,255,.08); }
        .nx-tb-head b { margin-right:6px; }
        .nx-tb-proj { font-size:10px; padding:1px 7px; border-radius:999px; background:rgba(66,114,196,.12); border:1px solid rgba(66,114,196,.3); color:#93b4ea; white-space:nowrap; max-width:38%; overflow:hidden; text-overflow:ellipsis; cursor:pointer; flex-shrink:0; }
        .nx-tb-proj i { margin-right:4px; font-size:9px; }
        .nx-tb-proj.vazio { background:transparent; border-style:dashed; border-color:#3a3a3a; color:#6b7280; opacity:0; }
        .nx-tb-row:hover .nx-tb-proj.vazio { opacity:1; }
        .nx-tb-projsel, .nx-tb-rowproj { background:#050505; border:1px solid #262626; border-radius:6px; padding:4px 6px; color:#d3d3d3; font-size:11px; max-width:130px; outline:none; }
        .nx-tb-linkbtn { border:1px solid #262626; border-radius:6px; padding:0 10px; color:#9ca3af; cursor:pointer; }
        .nx-tb-linkbtn:hover { color:#fff; border-color:#4272c4; }
        .nx-tb-search { margin-top:8px; padding-top:8px; border-top:1px dashed #262626; }
        .nx-tb-search-input { width:100%; background:#050505; border:1px solid #262626; border-radius:6px; padding:5px 8px; color:#e5e5e5; font-size:12px; outline:none; }
        .nx-tb-search-input:focus { border-color:#4272c4; }
        .nx-tb-results { margin-top:6px; max-height:180px; overflow-y:auto; }
        .nx-tb-res { display:flex; align-items:center; gap:8px; padding:5px 6px; border-radius:6px; cursor:pointer; }
        .nx-tb-res:hover { background:rgba(66,114,196,.14); }
        .nx-tb-res i { color:#4272c4; font-size:10px; }
        #nx-sel-fab { position:fixed; z-index:9000; display:none; background:#4272c4; color:#fff; font-size:11px; font-weight:600; padding:5px 10px; border-radius:999px; box-shadow:0 6px 18px rgba(0,0,0,.5); cursor:pointer; white-space:nowrap; display:none; }
        #nx-sel-fab span[data-fab] { cursor:pointer; padding:0 2px; }
        #nx-sel-fab span[data-fab]:hover { text-decoration:underline; }
        #nx-sel-fab .fab-sep { display:inline-block; width:1px; height:12px; background:rgba(255,255,255,.4); margin:0 8px; vertical-align:middle; }

        /* ---- Motion: carregamento, entradas, feedback ---- */
        @keyframes nxIn    { from { opacity:0; transform:translateY(8px); } to { opacity:1; transform:none; } }
        @keyframes nxFade  { from { opacity:0; } to { opacity:1; } }
        @keyframes nxPop   { from { opacity:0; transform:translateY(12px) scale(.96); } to { opacity:1; transform:none; } }
        @keyframes nxSlide { from { opacity:0; transform:translateX(22px); } to { opacity:1; transform:none; } }
        @keyframes nxBar   { 0% { transform:translateX(-100%); } 100% { transform:translateX(250%); } }
        @keyframes nxBreath{ 0%,100% { transform:scale(1); box-shadow:0 0 0 0 rgba(66,114,196,.0), 0 10px 30px rgba(0,0,0,.6); } 50% { transform:scale(1.06); box-shadow:0 0 0 10px rgba(66,114,196,.10), 0 14px 38px rgba(0,0,0,.7); } }
        @keyframes nxPulse { 0% { box-shadow:0 0 0 0 rgba(16,185,129,.5); } 100% { box-shadow:0 0 0 12px rgba(16,185,129,0); } }
        @keyframes nxToastIn  { from { opacity:0; transform:translateY(14px) scale(.96); } to { opacity:1; transform:none; } }
        @keyframes nxToastOut { to { opacity:0; transform:translateY(8px) scale(.98); } }

        #nx-splash { position:fixed; inset:0; z-index:9999; background:#000; display:flex; align-items:center; justify-content:center; transition:opacity .4s ease, visibility .4s; }
        #nx-splash.out { opacity:0; visibility:hidden; pointer-events:none; }
        .nx-splash-box { display:flex; flex-direction:column; align-items:center; gap:14px; animation:nxPop .5s ease-out both; }
        .nx-splash-logo { width:72px; height:72px; border-radius:20px; background:#0a0a0a; border:1px solid #262626; display:flex; align-items:center; justify-content:center; padding:14px; animation:nxBreath 2.2s ease-in-out infinite; }
        .nx-splash-logo img { width:100%; height:100%; object-fit:contain; }
        .nx-splash-name { font-size:1.4rem; font-weight:800; letter-spacing:.18em; color:#fff; }
        .nx-splash-bar { width:160px; height:3px; border-radius:999px; background:#1a1a1a; overflow:hidden; }
        .nx-splash-bar span { display:block; width:40%; height:100%; border-radius:999px; background:#4272c4; animation:nxBar 1.1s ease-in-out infinite; }
        .nx-splash-text { font-size:12px; font-weight:500; color:#6b6b6b; min-height:16px; }

        /* telas, painel lateral e modais */
        #main-tasks-view:not(.hidden), #main-notepad-view:not(.hidden) { animation:nxIn .35s cubic-bezier(.2,.8,.2,1) both; }
        #taskDetailDrawer:not(.hidden) { animation:nxSlide .28s cubic-bezier(.2,.8,.2,1) both; }
        .fixed.inset-0:not(.hidden) { animation:nxFade .2s ease-out; }
        .fixed.inset-0:not(.hidden) > div { animation:nxPop .28s cubic-bezier(.2,.8,.2,1) both; }

        /* botoes: sobe no hover, afunda no clique */
        button:not(:disabled) { transition:transform .2s ease-out, background-color .18s ease, border-color .18s ease, color .18s ease, box-shadow .2s ease, opacity .18s ease; }
        button:not(:disabled):hover { transform:translateY(-1px); }
        .note-toolbar button:hover { transform:none; }
        button:not(:disabled):active { transform:translateY(0) scale(.97) !important; transition-duration:.08s; }
        aside button i, header button i { transition:transform .2s ease; }
        aside button:hover i, header button:hover i { transform:scale(1.12); }
        input, select, textarea { transition:border-color .18s ease, box-shadow .18s ease, background-color .18s ease; }
        .nx-cloud-pop { animation:nxPulse .9s ease-out; border-radius:999px; }

        /* confirmacao (toast) */
        #nx-toasts { position:fixed; right:20px; bottom:20px; z-index:9998; display:flex; flex-direction:column; gap:8px; pointer-events:none; }
        .nx-toast { background:#141414; color:#fff; border:1px solid #262626; font-size:12px; font-weight:600; padding:10px 14px; border-radius:12px; box-shadow:0 10px 30px rgba(0,0,0,.6); display:flex; align-items:center; gap:8px; animation:nxToastIn .3s cubic-bezier(.2,.8,.2,1) both; }
        .nx-wc { width:46px; display:flex; align-items:center; justify-content:center; color:#d3d3d3; background:transparent; border:0; cursor:default; }
        .nx-wc:hover { background:rgba(255,255,255,.1); }
        .nx-wc-close:hover { background:#e81123; color:#fff; }
        #updToast { position:fixed; top:56px; right:16px; z-index:200; width:340px; max-width:calc(100vw - 32px); background:#101010; border:1px solid #2a2a2a; border-radius:12px; box-shadow:0 14px 40px rgba(0,0,0,.65); padding:12px; animation:nxToastIn .3s cubic-bezier(.2,.8,.2,1) both; }
        #updToast.hidden { display:none; }
        .upd-toast-head { display:flex; gap:10px; align-items:flex-start; }
        .upd-toast-ico { width:30px; height:30px; border-radius:8px; background:rgba(66,114,196,.18); color:#7aa7f0; display:flex; align-items:center; justify-content:center; flex-shrink:0; }
        .upd-toast-txt { flex:1; min-width:0; }
        .upd-toast-title { font-size:13px; font-weight:700; color:#fff; }
        .upd-toast-sub { font-size:11px; color:#8a8a8e; margin-top:2px; }
        .upd-toast-x { color:#6b7280; padding:2px 4px; cursor:pointer; }
        .upd-toast-x:hover { color:#fff; }
        .upd-toast-notes { margin-top:10px; padding:8px 10px; max-height:140px; overflow-y:auto; background:#070707; border:1px solid #232323; border-radius:8px; font-size:12px; color:#c9c9c9; white-space:pre-wrap; overflow-wrap:anywhere; }
        .upd-toast-actions { display:flex; flex-wrap:wrap; gap:6px; margin-top:12px; }
        .upd-btn, .upd-btn-main { font-size:12px; font-weight:600; padding:5px 12px; border-radius:7px; cursor:pointer; border:1px solid #2f2f2f; color:#d3d3d3; background:#181818; }
        .upd-btn:hover { background:#222; color:#fff; }
        .upd-btn-main { background:#4272c4; border-color:#4272c4; color:#fff; }
        .upd-btn-main:hover { background:#5282d4; }
        .upd-btn-main:disabled { opacity:.5; cursor:default; }
        .upd-btn-link { border-color:transparent; background:transparent; color:#7aa7f0; padding-left:6px; padding-right:6px; }
        .upd-btn-link:hover { background:rgba(66,114,196,.12); color:#a9c6f7; }
        .upd-toast-bar { height:5px; background:#222; border-radius:99px; overflow:hidden; margin-top:12px; }
        .upd-toast-bar span { display:block; height:100%; width:0; background:#4272c4; transition:width .3s; }
        .nx-toast i { color:#34d399; }
        .nx-toast.out { animation:nxToastOut .25s ease-in both; }
        @media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation-duration:.01ms !important; animation-iteration-count:1 !important; transition-duration:.01ms !important; } }
    </style>
</head>
<body class="h-full w-full flex flex-col antialiased overflow-hidden select-none bg-[#000000] text-[#d3d3d3]">

    <!-- TELA DE CARREGAMENTO -->
    <div id="nx-splash" role="status" aria-live="polite">
        <div class="nx-splash-box">
            <div class="nx-splash-logo"><img id="nx-splash-img" alt="NEXUS"></div>
            <div class="nx-splash-name">NEXUS</div>
            <div class="nx-splash-bar"><span></span></div>
            <div class="nx-splash-text" id="nx-splash-text">Iniciando...</div>
        </div>
    </div>

    <!-- HEADER ESTILO NOTION -->
    <header id="nx-titlebar" class="h-12 bg-[#0a0a0a] border-b border-[#262626] px-4 flex items-center justify-between z-30 select-none flex-shrink-0 w-full">
        <div class="flex items-center gap-2.5">
            <div class="w-6 h-6 flex items-center justify-center bg-transparent flex-shrink-0">
                <img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAGAAAABgCAYAAADimHc4AAAK+0lEQVR42u2da6xdRRXH/+vce6GWUh6JyKNAC1KNaUqBgopo1EQoIK9gDIm1mOADHzGG4BfBEHwgEI0xGI1fRHm0QvCDAiYQRRGQGgm+EPoAUcFaobRQQik9j58fzhozjnufs/d53HPO7Z7k5t59z5y9Z6//zH89ZmaNVJWRFpvERgOW0XbMjAqA4Qp+ytvcMrNW8llNUs2BaFYADF7wCoL160MkzfcquyQ9l3yuSQDCxlzwNUk1M2v49UpJZ0haLmmJpIO86g5JT0v6k6R7zOwRrz+dNVqqUoDjgZnoejlwE7CV7mWr110RfX/G9UZVCgh/2nu+gCOBLwPbIgHvAepAI/mp+2ehbAO+ChwVRpOPiKrk8XzgbuB1wCeAxyOB1oFmgRHQ9LqhPAF8EpifPqcqSc/0v88EfpkIvkX50kpGxP3A2RHI/x1pFc+3r08AbgZejQTfKNDbu42KRjQidgO3ACfutfrBBR/z/BHO1c/nUEieUJsJEN3AiilsG3ANsChpk+1NPL+f8/xfStBN3JvrbvFsTf7X6EJLMbiPu35YMKf1g3N7TDergF8llk2zBJ//GrgIONp/LnKOj+/X6kJdqX44K4wAp6XanKGb6PpE4Id99NiNwGdCj02etR/wKWBDHyPqZuCkxCS2SRX+dNSjDnPO3VqC52PO3g5cCyxO9UiwoiKdcrQ/64WSzwod4d/+rMOzOtGk8HwwK/cHPuo9tww9BIG9BtxWxGrJsKpWAD/yexTxI1Ka2wx8HFgYdaipcef5mG7eD/yihCOV9tT7gfOzPOSS7Tg3w68o0477gHPLtmPUcZtbStjzac97yrn8gH56XjISF7rFtbnHkbgbWDt28aUucZuy3Ps88PVgm0fRzEHqosOB64HnMpRwEV30wljElwrGbYr2rob3rlOGNcwzrLGVPkobPVpjo4sv9Rm3Se3vh1xX1GbD/o79EQflbOCBPvyREF+qDWrEFupFwLKScZs8e37/lK9nkTrDCF4AfLoP/yHEl5ZF72LDEH5o8MXAlhIc2kjs+esiDh1ZDCZ9tuuwa/vwH7YAFw8chET4l0cP3FOil7wGrPMpxbGKQmZYcSe5TtrdgxXXAD4/UBAi4V+SzD4V5ckHgXOSOPzYOTSJ2TrluumBEmZrPEt3SSy7QQj/VKePImHfUDbFcZtJiTRmRGzT+FIRut0OnNoXCD40a04VP456QaeeD/BP4CvAGyc51p7oh2OBLwHPJu+aVYKM7ghWXU/vHvWC44Ed/tBunI/z54H+3Xkxv05gQHEG2Nf/PsCtHQrohJbL7PieR0HEh1dGHFdkHrYF/BH4yLjzfgl9cLG/U7dOSCKrK3ryDyL6MeCuEgCkw/Nu4J1Jj6qNseDTiaPT/B1aBagnC4A7w31LNyQado8WGHZZdBTqvwx8G1g6yBjPkDl/KXADsDPjfYq+Py67haVBSAJsT0SOSdllIbFH+Tf3Iw4YJ6sosXoWApd5W7PeoWhpRjGjI/sBYHE0mdIs4A0W8QvWAxdGHDsS/ZCsR5oGLgAeLmH3d/KHmlHIZXEnAPrl45akaUlTkhqSstbnm6QZSU2v81ZJ6yStA04xs4aZNWfLMw6er5m1zKwBnCzpVkm3SXqbt7Hpbc5qD15nyt+9r4W/vQIQBP2MpKskbfLG0AGI0OCmP/cDku71+PxRZlaXNDSfIQommpnVgUXAdZLukfRBb1Mj6lB5gsfrbJZ0tctAOe/c+/DsQkExxx0MLHFFW0ZpxcN3g3ucQ/GaM7zbSyPdVsTCS42K77hzdnCOjixMQf0CsAk4LvreO9xsbRWMr2etz1k1KLM1w6w8PZm/KNu+nwGnRfc7zmUwMgA2ep0asE+k0D4cma9l4+t7gB8ELzI1EXucAVsOfD8SZtn5i9+7MxaU9j7+zoXkM3QA4mEeDfU3AF+I1gK1Ss6/bgGuBg7JEmrBeerXA1d5fKpMjL8VrRG6Ejg09pCjdxwrAGo58fU3AzcCr/Rotj7mI2pep/nixKycB3wI+HOPZuUuX8H3lqz5i37kM3QAsgTi16uAe/tYn3MX8N60p2c85z3AnX085+fAWZ0WCEwEADmBrQU9rJSLe+ZO4HvAsRnPOQb4LvBSjyNtM/CxyBLLdRAnCoCcWMthPv/6XEmzNQD1rIc1DgIO9PDBMyV0TSNZj3R9mbWgEwlAh/U5a6P7FVm/mS5fLLssph7da517wqWsrUHKZ1ZDw2aGu/81Dwc8Imm1pAskrXcPsyap3iGsEdz/hqR3SXq3/x3CInnhg7rfe1rSb/2Zq83sd8Hf8LDIrKY7GEls3uMw9Sg08FO1N2BfJukpj8PIBZvX7hDWaEbAZZVwjxm1N3NfLukMM/tJu2MybWb1UW3mHunkiO+AbzkQL5vZNyWdLulbkl5JhKyc+FJeyCIGZ5ekGySdbmbfkLTTn0nYhT+qMvLZqUBLwdY2s7+a2eckrZJ0ZyToRsHIYyuKVpqkuyWtMrPPmtmTwUcZBd2MJQAJEPVgtprZQx4xXSPp0Yhm6BKlDfT0B//uhWb2YDArnW7GJq3N2M3PmlnTFfWUpIaZrXVaukLSFu/V5AjfJP1L0hclvc/MbpVUd0Ab45g9ZWz3PvkkTTBbt5vZNcDDPnlyqFNNLaKdIPzVZnZf9N3mqHl+okZAjn4IXukGSS/mmJrmnz3hdafHhecnFoDYonH6mN9l1E5Lmu91JyJr1qRtRm4WUMLNSXqhvTdbSAVAVSoAKgCqUgFQAVABUJUKgAqAqlQATGxhmAA01XkSZB9J83LSyc/lYv7O8yTt26FeS11CI90A2Cnp1QykzW+8SNIKjzjO7BXdvS34GX/nE1wGraQDBlntkvRSLwDgyyh2qj0JkgWA1I4+XgYsMbPdk7YbsgfhhzD3bmCJ2osIwr6ILAC2mNlOX3HRKgyAo1vz3+tz2jPlyJ8s6Q7g/Gi3y5xKCxyWP/psXR04T9Idkla6DPI2dKzvWddGK4CX+6bjvDTBcfKO24eRFnjoK9E60E1GeuXbokSAjQ7plHcAy2NZ9oy8r9fvlKogKyXN4uglpicNgGSZ+2Lga0kqm0aXVAU3+gKDWr+cFxI0bemynSddNjiwZB2zCUBOso6NBZc/xrmDlvXV++Oe4L/XRCuOZzVdzWwAMMB0NXVgTSy7QfDgSBM2DROAnIRN65KEr2USNl0egTiUrFlrZjtl2ZCWy+elLNs+VinL0gZHOmHWkvYNGoAhJ+0bbm6kIaStPKdb2spBATDRaSs7WAr9Jm5tdkvc2i8AcypxawdbeWipi/vctTn3Uhd3sSKGkbx7pgcAZvjf5N2XAk+WMCvHP3l3ltccXQ86fX3Nd0J2A+CYhH7OYy6nr+/i0AziAIfbg/9A+8SlTV1yVxzhdU9kbzrAIUc/DOoIkxc9bcHJkbmYBcAGV7BXeTCsF1002UeY5PkOUa/s5xCfv0eCbWUkCtwBPN2jPT+3DvHJs7/9updjrIpmbezFH5mbx1gViDSWPcit2eXzVkkg946D3HJiMP0cZdhLqY4yLDDbVPYwz6I5PKvDPIv4D1TH2Y6NfqgOdB6x/1DkSPNmhtCrI82HGF+6KXLk6JBnaKvXHd+4TVRszIGoqb0+KeSSOEntrCrLJb1d0lFe9R+SfiPpMUn3eBqcEE1tjSoTysQDEOsHqb17PgJmqaQ3eZWNkjaGTdlp/XEuk3asSMiA8n+9OowWtVPQTMxe4Ym0f6PV2HGuCMY9LUFVxrD8B8dhzR63a2DrAAAAAElFTkSuQmCC" alt="NEXUS" class="w-full h-full object-contain">
            </div>
            <span class="font-bold text-sm tracking-wide text-white">NEXUS</span>
            <button id="app-version-badge" onclick="abrirUpdateModal()" title="Ver atualizacoes" class="text-[10px] text-[#8a8a8e] font-mono px-1.5 py-0.5 rounded bg-white/5 border border-white/5 hover:text-white hover:border-white/20 transition cursor-pointer">__APP_VERSION__</button>
            <button id="updateDot" onclick="abrirUpdateModal()" title="Nova versao disponivel" class="hidden items-center gap-1 text-[10px] font-bold px-1.5 py-0.5 rounded bg-[#4272c4]/20 border border-[#4272c4]/40 text-sky-200 cursor-pointer animate-pulse">
                <i class="fa-solid fa-arrow-up text-[8px]"></i><span id="updateDotLabel">novo</span>
            </button>
        </div>

        <div class="flex items-center gap-3 mr-auto ml-3">
            <!-- Perfil: o avatar abre o modal de edição. -->
            <button type="button" onclick="openProfileModal()" id="header-profile-btn" title="Perfil" class="w-7 h-7 rounded-full bg-white/10 border border-white/10 flex items-center justify-center text-white font-bold text-[11px] overflow-hidden flex-shrink-0 hover:border-white/30 transition cursor-pointer">
                <img id="profile-avatar-img" src="" class="w-full h-full object-cover hidden" alt="Avatar">
                <span id="profile-initials-sidebar">?</span>
            </button>

            <!-- Estado da nuvem: so icone e estado, sem nome do servico. -->
            <div id="dbStatusBar" class="hidden md:flex items-center gap-2 bg-white/5 border border-white/5 px-3 py-1 rounded-full text-xs select-none" title="Nuvem">
                <span id="status-dot-indicator" class="w-2 h-2 rounded-full bg-emerald-500"></span>
                <i id="cloudBadgeIcon" class="fa-solid fa-cloud text-[11px] text-gray-500"></i>
                <span id="db-filepath-text" class="hidden text-[#8a8a8e] font-medium truncate max-w-[200px]"></span>
                <span id="status-save-label" class="text-gray-400 font-sans text-[11px]">Pronto</span>
            </div>
        </div>

        <div class="flex items-center gap-1.5">
            <!-- Botão de Notificações / Sino de Vencimentos -->
            <button id="notifBellBtn" onclick="abrirNotificacoesModal()" class="notion-btn px-2.5 py-1 rounded text-xs text-gray-300 hover:text-white flex items-center gap-1.5 cursor-pointer relative" title="Central de Notificações de Prazos">
                <i id="notifBellIcon" class="fa-regular fa-bell text-xs"></i>
                <span class="hidden sm:inline">Prazos</span>
                <span id="notifBadgeCount" class="hidden absolute -top-1.5 -right-1.5 px-1.5 py-0.2 bg-rose-600 text-white font-bold text-[9px] rounded-full border border-[#0a0a0a] shadow-sm">0</span>
            </button>

            <button onclick="executeDiskSave(true)" class="notion-btn px-2.5 py-1 rounded text-xs text-gray-300 hover:text-white flex items-center gap-1.5 cursor-pointer" title="Salvar no Disco">
                <i class="fa-regular fa-floppy-disk text-xs"></i> <span>Salvar</span>
            </button>
            <button onclick="exportDatabaseFull()" class="notion-btn px-2.5 py-1 rounded text-xs text-gray-300 hover:text-white flex items-center gap-1.5 cursor-pointer" title="Exportar o banco INTEIRO (tarefas, categorias, projetos, Vault e perfil)">
                <i class="fa-solid fa-file-export text-xs"></i> <span>Exportar</span>
            </button>
            <button onclick="triggerImportBackup()" class="notion-btn px-2.5 py-1 rounded text-xs text-sky-400 hover:text-white flex items-center gap-1.5 cursor-pointer" title="Importar backup (.json) ou CSV antigo">
                <i class="fa-solid fa-file-import text-xs"></i> <span>Importar</span>
            </button>
            <input type="file" id="csvFileInput" accept=".json,.csv,application/json,text/csv" class="hidden" onchange="importDatabaseFromFile(event)">
        </div>
        <div id="nx-winctl" class="hidden items-stretch flex-shrink-0" style="height:48px;margin:0 -16px 0 12px">
            <button type="button" onclick="nxWin('win_minimize')" class="nx-wc" title="Minimizar" aria-label="Minimizar"><svg width="10" height="10" viewBox="0 0 10 10"><path d="M0 5h10" stroke="currentColor"/></svg></button>
            <button type="button" onclick="nxWin('win_toggle_maximize')" class="nx-wc" id="nx-wc-max" title="Maximizar" aria-label="Maximizar"></button>
            <button type="button" onclick="nxWin('win_close')" class="nx-wc nx-wc-close" title="Fechar" aria-label="Fechar"><svg width="10" height="10" viewBox="0 0 10 10"><path d="M0 0l10 10M10 0L0 10" stroke="currentColor"/></svg></button>
        </div>
    </header>

    <!-- BARRA DE AÇÕES EM MASSA (MULTI-SELEÇÃO) -->
    <div id="batch-actions-bar" class="hidden bg-[#0d0d12] border-b border-[#4272c4]/40 px-6 py-2 flex items-center justify-between text-xs transition-all z-20">
        <div class="flex items-center gap-3">
            <span class="font-bold text-sky-300"><i class="fa-solid fa-check-double mr-1.5"></i> <span id="batch-selected-count">0 itens selecionados</span></span>
            <button onclick="clearAllSelections()" class="text-gray-400 hover:text-white cursor-pointer underline">Limpar Seleção</button>
        </div>
        <div class="flex items-center gap-2">
            <button onclick="batchSetMyDay(true)" class="notion-btn px-3 py-1 bg-amber-600/20 border border-amber-500/30 text-amber-300 hover:bg-amber-600/40 rounded cursor-pointer" title="Adicionar as tarefas selecionadas ao Meu Dia">
                <i class="fa-regular fa-sun mr-1"></i> Add ao Meu Dia
            </button>
            <button onclick="batchSetMyDay(false)" class="notion-btn px-3 py-1 bg-white/5 border border-white/10 text-gray-300 hover:bg-white/10 rounded cursor-pointer" title="Remover as tarefas selecionadas do Meu Dia">
                <i class="fa-regular fa-circle-xmark mr-1"></i> Remover do Meu Dia
            </button>
            <button onclick="batchMarkDone()" class="notion-btn px-3 py-1 bg-emerald-600/20 border border-emerald-500/30 text-emerald-300 hover:bg-emerald-600/40 rounded cursor-pointer">
                <i class="fa-solid fa-check mr-1"></i> Concluir Tarefas
            </button>
            <button onclick="batchDeleteSelectedItems()" class="notion-btn px-3 py-1 bg-rose-600/20 border border-rose-500/30 text-rose-300 hover:bg-rose-600/40 rounded cursor-pointer">
                <i class="fa-regular fa-trash-can mr-1"></i> Excluir Selecionados
            </button>
        </div>
    </div>

    <!-- MAIN APP WRAPPER -->
    <div class="flex-1 flex flex-col md:flex-row overflow-hidden w-full h-[calc(100vh-3rem)] relative">
        
        <!-- SIDEBAR ESTILO NOTION -->
        <aside id="nx-sidebar" class="w-64 bg-[#0a0a0a] border-r border-[#262626] flex flex-col flex-shrink-0 z-20 h-full select-none">
            <div class="p-3 border-b border-[#262626] flex flex-col gap-2.5">
                <div class="flex items-center justify-between sb-top">
                    <span class="text-[11px] font-bold text-[#8a8a8e] uppercase tracking-wider px-1">Menu</span>
                    <button id="sb-toggle" onclick="toggleSidebar()" title="Recolher menu" class="w-8 h-8 rounded-full flex items-center justify-center text-gray-400 hover:text-white hover:bg-white/10 cursor-pointer"><i class="fa-solid fa-table-columns text-xs"></i></button>
                </div>
                <div class="grid grid-cols-2 gap-1 p-1 rounded-xl bg-white/5 border border-white/5 font-semibold">
                    <button id="mode-btn-tasks" title="Tarefas" onclick="switchAppMode('tasks')" class="seg-tab flex items-center justify-center gap-2 bg-[#161616] text-white border border-white/10 transition cursor-pointer">
                        <i class="fa-solid fa-list-check text-xs"></i> Tarefas
                    </button>
                    <button id="mode-btn-notepad" title="Vault" onclick="switchAppMode('notepad')" class="seg-tab flex items-center justify-center gap-2 text-gray-400 hover:text-white transition cursor-pointer">
                        <i class="fa-solid fa-book-bookmark text-xs"></i> Vault
                    </button>
                </div>
            </div>

            <div id="sidebar-tasks-panel" class="flex-1 overflow-y-auto p-2 space-y-0.5 text-xs">
                <button title="Nova tarefa" onclick="document.getElementById('quickTaskInput').focus()" class="nav-btn notion-btn w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded font-medium text-gray-200 cursor-pointer">
                    <i class="fa-solid fa-plus text-xs w-4 text-center"></i> <span class="flex-1 text-left">Nova tarefa</span>
                </button>
                <div class="pb-1.5 pt-1">
                    <div class="relative" id="sb-search" onclick="if (document.getElementById('nx-sidebar').classList.contains('sb-collapsed')) { toggleSidebar(false); document.getElementById('searchInput').focus(); }" title="Buscar tarefas">
                        <i class="fa-solid fa-magnifying-glass absolute left-2.5 top-1/2 -translate-y-1/2 text-gray-500 text-xs"></i>
                        <input type="text" id="searchInput" oninput="debouncedRenderTasksList()" placeholder="Buscar tarefas..." class="w-full pl-8 pr-2.5 py-1.5 bg-white/5 hover:bg-white/10 focus:bg-white/10 border border-transparent focus:border-white/20 rounded text-xs text-gray-200 placeholder-gray-500 focus:outline-none transition">
                    </div>
                </div>

                <button title="Meu Dia" onclick="selectList('myday')" id="nav-myday" class="nav-btn notion-btn active w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded font-medium text-gray-300 cursor-pointer">
                    <i class="fa-regular fa-sun text-xs w-4 text-center text-amber-400"></i> <span class="flex-1 text-left">Meu Dia</span> <span id="badge-myday" class="text-[11px] text-gray-400 font-mono font-bold">0</span>
                </button>
                <button title="Planejadas" onclick="selectList('planned')" id="nav-planned" class="nav-btn notion-btn w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded font-medium text-gray-300 cursor-pointer">
                    <i class="fa-regular fa-calendar-check text-xs w-4 text-center text-sky-400"></i> <span class="flex-1 text-left">Planejadas</span> <span id="badge-planned" class="text-[11px] text-gray-400 font-mono font-bold">0</span>
                </button>
                <button title="Todas as Tarefas" onclick="selectList('all')" id="nav-all" class="nav-btn notion-btn w-full flex items-center gap-2.5 px-2.5 py-1.5 rounded font-medium text-gray-300 cursor-pointer">
                    <i class="fa-solid fa-bars-staggered text-xs w-4 text-center text-purple-400"></i> <span class="flex-1 text-left">Todas as Tarefas</span> <span id="badge-all" class="text-[11px] text-gray-400 font-mono font-bold">0</span>
                </button>

                <hr class="my-2.5 border-[#262626]">
                <div>
                    <div class="sb-section flex items-center justify-between px-2.5 py-1 text-[11px] font-bold text-[#8a8a8e] uppercase tracking-wider">
                        <span>Categorias</span>
                        <button onclick="openCategoryModal()" class="text-gray-500 hover:text-white cursor-pointer transition p-0.5" title="Nova Categoria"><i class="fa-solid fa-plus text-xs"></i></button>
                    </div>
                    <div id="sidebar-categories" class="space-y-0.5"></div>
                </div>

                <hr class="my-2.5 border-[#262626]">
                <div>
                    <div class="sb-section flex items-center justify-between px-2.5 py-1 text-[11px] font-bold text-[#8a8a8e] uppercase tracking-wider">
                        <span>Projetos</span>
                        <button onclick="openProjectModal()" class="text-gray-500 hover:text-white cursor-pointer transition p-0.5" title="Novo Projeto"><i class="fa-solid fa-plus text-xs"></i></button>
                    </div>
                    <div id="sidebar-projects" class="space-y-0.5"></div>
                </div>
            </div>

            <!-- SIDEBAR VAULT NOTES PANEL WITH MULTI-SELECTION -->
            <div id="sidebar-notepad-panel" class="flex-1 flex flex-col p-2 overflow-y-auto space-y-2 hidden text-xs">
                <div class="sb-section flex items-center justify-between px-2 py-1 text-[11px] font-bold text-[#8a8a8e] uppercase tracking-wider">
                    <span>Estrutura do Vault</span>
                    <div class="flex items-center gap-1">
                        <button id="btn-expandir-tudo" onclick="expandirOuRecolherTudo()" class="notion-btn px-2 py-1 rounded text-gray-400 hover:text-white cursor-pointer" title="Expandir/Recolher tudo">
                            <i class="fa-solid fa-angles-up text-[9px]"></i>
                        </button>
                        <button onclick="addRootNote()" class="notion-btn px-2 py-1 rounded text-xs text-sky-400 hover:text-white flex items-center gap-1 cursor-pointer">
                            <i class="fa-solid fa-plus"></i> Nota
                        </button>
                    </div>
                </div>
                <div id="notepad-tree-container" ondragover="noteContainerDragOver(event)" ondrop="noteContainerDrop(event)" class="flex-1 overflow-y-auto space-y-0.5"></div>
                <div id="notepad-rail" class="nx-rail"></div>
            </div>
        </aside>

        <!-- MAIN TASKS & RESPONSIVE DRAWER WORKSPACE -->
        <main id="main-tasks-view" class="flex-1 flex h-full overflow-hidden bg-[#000000] relative min-w-0 transition-all">
            
            <div class="flex-1 flex flex-col h-full overflow-hidden min-w-0">
                <header class="px-6 py-4 flex items-center justify-between border-b border-[#262626] flex-wrap gap-2 flex-shrink-0">
                    <div class="flex items-center gap-3 min-w-0">
                        <i id="current-list-icon" class="fa-regular fa-sun text-xl text-amber-400 flex-shrink-0"></i>
                        <div class="min-w-0">
                            <h2 id="current-list-title" class="text-xl font-bold text-white tracking-tight truncate">Meu Dia</h2>
                            <span id="current-list-subtitle" class="text-xs text-[#8a8a8e] font-medium truncate block">Tarefas em foco para hoje</span>
                        </div>
                    </div>

                    <div class="flex items-center gap-2 flex-shrink-0">
                        <select id="nx-split-filtro" class="nx-split-only nx-split-sel" onchange="selectList(this.value)" title="Lista exibida ao lado da página"></select>
                        <div class="flex flex-wrap items-center bg-white/5 border border-white/5 p-0.5 rounded text-xs font-semibold">
                            <button id="view-mode-list" onclick="setViewMode('list')" class="px-2.5 py-1 rounded bg-[#161616] text-white border border-white/10 transition cursor-pointer">
                                <i class="fa-solid fa-list mr-1"></i> Lista
                            </button>
                            <button id="view-mode-kanban" onclick="setViewMode('kanban')" class="px-2.5 py-1 rounded text-gray-400 hover:text-white transition cursor-pointer">
                                <i class="fa-solid fa-table-columns mr-1"></i> Kanban
                            </button>
                        </div>
                        <button class="nx-split-only nx-split-x" onclick="nxToggleTarefasVault(false)" title="Fechar o split de tarefas"><i class="fa-solid fa-xmark"></i></button>
                    </div>
                </header>

                <div class="px-6 pt-3 pb-1 flex-shrink-0" id="quick-input-container">
                    <div class="bg-[#0a0a0a] border border-[#262626] hover:border-white/20 focus-within:border-[#4272c4]/50 rounded p-2.5 flex items-center gap-3 transition">
                        <button onclick="createNewTaskFromInput()" class="text-[#4272c4] hover:text-sky-300 transition cursor-pointer">
                            <i class="fa-solid fa-plus text-sm"></i>
                        </button>
                        <input type="text" id="quickTaskInput" onkeydown="if(event.key==='Enter') createNewTaskFromInput()" placeholder="Adicionar uma tarefa no NEXUS... (Pressione Enter)" class="w-full min-w-0 bg-transparent text-xs text-gray-100 placeholder-gray-500 focus:outline-none font-medium">
                    </div>
                </div>

                <div class="flex-1 px-6 py-2 overflow-y-auto space-y-2 pb-12 min-h-0" id="main-content-scroll">
                    <div id="list-view-container" class="space-y-2">
                        <div id="active-tasks-list" class="space-y-2"></div>
                        <div id="completed-section" class="pt-4 hidden">
                            <button onclick="toggleCompletedTasks()" class="notion-btn flex items-center gap-2 px-2.5 py-1 rounded text-xs font-semibold text-gray-400 hover:text-white transition cursor-pointer mb-2">
                                <i id="completed-chevron" class="fa-solid fa-chevron-down text-xs transition-transform"></i> Concluídas <span id="completed-count" class="px-1.5 py-0.5 bg-white/5 rounded font-mono">0</span>
                            </button>
                            <div id="completed-tasks-list" class="space-y-2"></div>
                        </div>
                    </div>

                    <!-- min-w-0 em cada coluna: sem isso, itens de grid nao encolhem
                         abaixo do conteudo e os cards vazam para fora da coluna. -->
                    <div id="kanban-view-container" class="hidden grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-3 h-full pb-6">
                        <div class="nx-kb-col flex flex-col min-w-0 bg-[#0a0a0a] border border-[#262626] rounded p-2.5" data-kb="todo" ondragover="nxKbOver(event)" ondragleave="nxKbLeave(event)" ondrop="nxKbDrop(event)">
                            <span class="text-xs font-bold text-gray-400 uppercase tracking-wider pb-2 border-b border-[#262626] mb-2 flex justify-between gap-2"><span class="truncate">A Fazer</span> <span id="kanban-count-todo" class="font-mono flex-shrink-0">0</span></span>
                            <div id="kanban-col-todo" class="space-y-2 flex-1 overflow-y-auto overflow-x-hidden min-h-[140px] min-w-0"></div>
                        </div>
                        <div class="nx-kb-col flex flex-col min-w-0 bg-[#0a0a0a] border border-[#262626] rounded p-2.5" data-kb="progress" ondragover="nxKbOver(event)" ondragleave="nxKbLeave(event)" ondrop="nxKbDrop(event)">
                            <span class="text-xs font-bold text-sky-400 uppercase tracking-wider pb-2 border-b border-[#262626] mb-2 flex justify-between gap-2"><span class="truncate">Em Execução</span> <span id="kanban-count-progress" class="font-mono flex-shrink-0">0</span></span>
                            <div id="kanban-col-progress" class="space-y-2 flex-1 overflow-y-auto overflow-x-hidden min-h-[140px] min-w-0"></div>
                        </div>
                        <div class="nx-kb-col flex flex-col min-w-0 bg-[#0a0a0a] border border-[#262626] rounded p-2.5" data-kb="review" ondragover="nxKbOver(event)" ondragleave="nxKbLeave(event)" ondrop="nxKbDrop(event)">
                            <span class="text-xs font-bold text-amber-400 uppercase tracking-wider pb-2 border-b border-[#262626] mb-2 flex justify-between gap-2"><span class="truncate">Quase Pronto</span> <span id="kanban-count-review" class="font-mono flex-shrink-0">0</span></span>
                            <div id="kanban-col-review" class="space-y-2 flex-1 overflow-y-auto overflow-x-hidden min-h-[140px] min-w-0"></div>
                        </div>
                        <div class="nx-kb-col flex flex-col min-w-0 bg-[#0a0a0a] border border-[#262626] rounded p-2.5" data-kb="done" ondragover="nxKbOver(event)" ondragleave="nxKbLeave(event)" ondrop="nxKbDrop(event)">
                            <span class="text-xs font-bold text-emerald-400 uppercase tracking-wider pb-2 border-b border-[#262626] mb-2 flex justify-between gap-2"><span class="truncate">Concluído</span> <span id="kanban-count-done" class="font-mono flex-shrink-0">0</span></span>
                            <div id="kanban-col-done" class="space-y-2 flex-1 overflow-y-auto overflow-x-hidden min-h-[140px] min-w-0"></div>
                        </div>
                    </div>

                </div>
            </div>

            <!-- RESPONSIVE RIGHT DRAWER (PAINEL LATERAL DE CONFIGURAÇÃO DA TAREFA) -->
            <!-- Antes era flex-shrink-0 com 384px fixos: numa janela pequena ele
                 tomava o espaço todo e sobrava quase nada para a lista. Agora
                 cede largura até 264px antes de a lista ficar apertada. -->
            <div id="taskDetailDrawer" class="nx-dt max-w-full h-full flex flex-col z-30 hidden">
                <div class="nx-dt-top">
                    <span id="taskDetailLabel" class="nx-dt-kicker"><i class="fa-regular fa-circle-dot"></i> Detalhes da tarefa</span>
                    <button type="button" onclick="closeTaskDetailDrawer()" class="nx-dt-x" title="Fechar" aria-label="Fechar detalhes da tarefa" autofocus><i class="fa-solid fa-xmark text-xs"></i></button>
                </div>

                <div class="flex-1 overflow-y-auto nx-dt-body" id="detailDrawerBody">
                    <textarea id="detailTaskTitle" rows="1" oninput="autoGrow(this); debouncedUpdateTaskTitle()" onkeydown="if(event.key==='Enter'){event.preventDefault();this.blur();}" class="nx-dt-title" placeholder="Título da tarefa"></textarea>

                    <div class="nx-dt-row"><span class="k"><i class="fa-regular fa-folder"></i> Projeto</span>
                        <span class="v"><span class="nx-dt-chip proj" id="detailProjChip"><span class="dot" id="detailProjDot"></span><select id="detailTaskProject" onchange="updateTaskFromDrawer()"></select></span></span></div>
                    <div class="nx-dt-row"><span class="k"><i class="fa-solid fa-tag"></i> Categoria</span>
                        <span class="v"><span class="nx-dt-chip cat"><select id="detailTaskCategory" onchange="updateTaskFromDrawer()"></select></span></span></div>
                    <div class="nx-dt-row"><span class="k"><i class="fa-regular fa-clock"></i> Prazo</span>
                        <span class="v"><input type="date" id="detailTaskDueDate" onchange="updateTaskFromDrawer()" class="nx-dt-date"></span></div>
                    <div class="nx-dt-row"><span class="k"><i class="fa-regular fa-flag"></i> Prioridade</span>
                        <span class="v"><span class="nx-dt-chip prio" id="detailPrioChip"><select id="detailTaskPriority" onchange="updateTaskFromDrawer()">
                            <option value="Baixa">Baixa</option>
                            <option value="Média">Média</option>
                            <option value="Alta">Alta</option>
                            <option value="Urgente">Urgente</option>
                        </select></span></span></div>
                    <div class="nx-dt-row"><span class="k"><i class="fa-solid fa-rotate"></i> Repetir</span>
                        <span class="v nx-rec-row">
                            <select id="detailTaskRecFreq" onchange="updateTaskFromDrawer()" class="nx-dt-sel">
                                <option value="">Não repete</option>
                                <option value="day">Diariamente</option>
                                <option value="weekday">Dias úteis (seg-sex)</option>
                                <option value="week">Semanalmente</option>
                                <option value="month">Mensalmente</option>
                                <option value="year">Anualmente</option>
                            </select>
                            <span id="detailTaskRecIntBox" class="nx-rec-int">a cada <input type="number" id="detailTaskRecInt" min="1" max="99" value="1" onchange="updateTaskFromDrawer()" class="nx-in"></span>
                        </span></div>
                    <div class="nx-dt-row"><span class="k"><i class="fa-regular fa-sun"></i> Meu Dia</span>
                        <span class="v"><button id="detailMyDayBtn" onclick="toggleMyDayFromDrawer()" class="nx-dt-myday">
                            <i id="detailMyDayIcon" class="fa-regular fa-sun text-amber-400 flex-shrink-0"></i>
                            <span id="detailMyDayLabel">Não está no Meu Dia</span>
                            <span id="detailMyDayAction" class="text-[10px] font-semibold text-sky-300 flex-shrink-0">Adicionar</span>
                        </button></span></div>

                    <div class="nx-dt-sec">
                        <div class="nx-dt-row"><span class="k"><i class="fa-solid fa-chart-simple"></i> Progresso</span><span id="detailProgressLabel" class="v nx-dt-pct">0%</span></div>
                        <input type="range" id="detailTaskProgress" min="0" max="100" step="5" oninput="updateProgressFromDrawer(this.value)" class="nx-dt-range">
                    </div>

                    <div class="nx-dt-sec">
                        <div class="nx-dt-row"><span class="k"><i class="fa-solid fa-list-check"></i> Etapas</span><span id="detailStepsProgress" class="v nx-dt-mute">0/0</span></div>
                        <div id="detailStepsContainer" class="nx-dt-steps"></div>
                        <div class="nx-dt-add"><i class="fa-solid fa-plus"></i><input type="text" id="newStepInput" onkeydown="if(event.key==='Enter') addStepFromDrawer()" placeholder="Adicionar etapa"></div>
                    </div>

                    <div class="nx-dt-sec">
                        <div class="nx-dt-row"><span class="k"><i class="fa-solid fa-paperclip"></i> Anexos <span id="detailAttachmentsCount" class="nx-dt-mute">0</span></span>
                            <button onclick="pickAttachmentForTask()" class="nx-dt-link"><i class="fa-solid fa-plus"></i> Anexar</button></div>
                        <div id="detailAttachmentsContainer" class="space-y-1"></div>
                    </div>

                    <div class="nx-dt-sec nx-dt-notes">
                        <i class="fa-regular fa-note-sticky"></i>
                        <textarea id="detailTaskNotes" oninput="autoGrow(this); debouncedUpdateTaskNotes()" rows="2" placeholder="Adicionar notas para esta tarefa..."></textarea>
                    </div>

                    <div class="nx-dt-foot">
                        <button onclick="deleteCurrentTaskFromDrawer()"><i class="fa-regular fa-trash-can"></i> Excluir tarefa</button>
                        <span id="detailCreatedAt" class="text-[10px] text-gray-500 font-mono"></span>
                    </div>
                </div>
            </div>
        </main>

        <!-- MAIN VAULT NOTES WORKSPACE -->
        <main id="main-notepad-view" class="flex-1 flex h-full overflow-hidden bg-[#000000] relative hidden min-w-0">
            <div id="note-editor-container" class="flex-1 flex flex-col h-full overflow-hidden">
                
                <!-- FORMATTING TOOLBAR WITH CLEAR FORMATTING -->
                <div class="note-toolbar border-b border-[#262626] flex-shrink-0 bg-[#0a0a0a]">
                    <div class="nt-title">
                        <button onclick="openNoteIconModal()" id="btn-current-note-icon" class="p-1.5 rounded bg-white/5 hover:bg-white/10 text-sky-400 cursor-pointer" title="Personalizar Ícone da Nota">
                            <i class="fa-regular fa-file-lines text-sm"></i>
                        </button>
                        <input type="text" id="noteTitleInput" oninput="saveNoteTitleLive()" class="bg-transparent text-lg font-bold text-white placeholder-gray-600 focus:outline-none flex-1 min-w-0 truncate" placeholder="Título da Nota">
                    </div>
                    
                    <div class="nt-actions flex items-center gap-1.5">
                        <button id="nt-tasks-btn" onclick="nxToggleTarefasVault()" class="notion-btn px-2 py-1 rounded text-xs text-gray-300 hover:text-white flex items-center gap-1 cursor-pointer" title="Ver as tarefas ao lado da página (Split View)">
                            <i class="fa-solid fa-list-check text-xs"></i> Tarefas
                        </button>
                        <button onclick="splitPane()" class="notion-btn px-2 py-1 rounded text-xs text-gray-300 hover:text-white flex items-center gap-1 cursor-pointer" title="Dividir a tela (Split View): abre outro painel ao lado">
                            <i class="fa-solid fa-table-columns text-xs"></i> Dividir
                        </button>
                        <button onclick="addChildNote(selectedNoteId)" class="notion-btn px-2 py-1 rounded text-xs text-sky-400 hover:text-white flex items-center gap-1 cursor-pointer" title="Criar Subnota">
                            <i class="fa-solid fa-code-branch text-xs"></i> Subnota
                        </button>
                        <button onclick="deleteCurrentNote()" class="notion-btn px-2 py-1 rounded text-xs text-rose-400 hover:bg-rose-500/10 cursor-pointer" title="Excluir Nota">
                            <i class="fa-regular fa-trash-can"></i>
                        </button>
                    </div>
                </div>

                <div id="editor-panes" class="flex-1 flex min-h-0 overflow-hidden bg-black"></div>

                <div class="h-7 border-t border-[#262626] px-6 flex items-center justify-between text-xs text-gray-500 font-mono flex-shrink-0 bg-[#0a0a0a]">
                    <span id="note-word-count">0 palavras • 0 caracteres</span>
                    <span id="note-last-saved">Salvo no Vault local</span>
                </div>
            </div>

        </main>

        <!-- PAINEL LATERAL DIREITO (abre pela barra de aplicativos) -->
        <aside id="nx-sidepanel" class="nx-sidepanel hidden">
            <div class="nx-sp-head"><span id="nx-sp-title"></span>
                <button type="button" onclick="nxFecharPainel()" title="Fechar"><i class="fa-solid fa-xmark"></i></button></div>
            <div class="nx-sp-body">

                <section class="nx-sec" data-p="formatacao" onmousedown="event.preventDefault()">
                    <div class="nx-lbl">Texto</div>
                    <div class="nx-grid">
                        <button onclick="formatDoc('bold')" title="Negrito (Ctrl+B)"><i class="fa-solid fa-bold"></i></button>
                        <button onclick="formatDoc('italic')" title="Itálico (Ctrl+I)"><i class="fa-solid fa-italic"></i></button>
                        <button onclick="formatDoc('underline')" title="Sublinhado (Ctrl+U)"><i class="fa-solid fa-underline"></i></button>
                        <button onclick="formatDoc('strikeThrough')" title="Tachado"><i class="fa-solid fa-strikethrough"></i></button>
                        <button onclick="codeFromSelection()" title="Converter seleção em código / script"><i class="fa-solid fa-code"></i></button>
                        <button onclick="abrirLinkModal()" title="Inserir / editar link (Ctrl+K)"><i class="fa-solid fa-link"></i></button>
                    </div>
                    <div class="nx-lbl">Blocos</div>
                    <div class="nx-grid">
                        <button onclick="formatDoc('formatBlock', '<h1>')" title="Título 1"><b>H1</b></button>
                        <button onclick="formatDoc('formatBlock', '<h2>')" title="Título 2"><b>H2</b></button>
                        <button onclick="formatDoc('formatBlock', '<p>')" title="Texto normal"><i class="fa-solid fa-paragraph"></i></button>
                        <button onclick="formatDoc('insertUnorderedList')" title="Lista com marcadores"><i class="fa-solid fa-list-ul"></i></button>
                        <button onclick="formatDoc('insertOrderedList')" title="Lista numerada"><i class="fa-solid fa-list-ol"></i></button>
                        <button onclick="formatDoc('insertHorizontalRule')" title="Divisor"><i class="fa-solid fa-minus"></i></button>
                    </div>
                    <div class="nx-lbl">Cor do texto</div>
                    <div class="nx-cores">
                        <button onclick="formatDoc('foreColor', '#e5e5e5')" style="background:#e5e5e5" title="Padrão"></button>
                        <button onclick="formatDoc('foreColor', '#4272c4')" style="background:#4272c4" title="Azul"></button>
                        <button onclick="formatDoc('foreColor', '#34d399')" style="background:#34d399" title="Verde"></button>
                        <button onclick="formatDoc('foreColor', '#fbbf24')" style="background:#fbbf24" title="Amarelo"></button>
                        <button onclick="formatDoc('foreColor', '#fb7185')" style="background:#fb7185" title="Vermelho"></button>
                        <button onclick="formatDoc('foreColor', '#a78bfa')" style="background:#a78bfa" title="Roxo"></button>
                    </div>
                    <div class="nx-lbl">Marca-texto</div>
                    <div class="nx-cores">
                        <button onclick="formatDoc('hiliteColor', '#4a441e')" style="background:#4a441e" title="Amarelo"></button>
                        <button onclick="formatDoc('hiliteColor', '#1e3a2f')" style="background:#1e3a2f" title="Verde"></button>
                        <button onclick="formatDoc('hiliteColor', '#1e2f4a')" style="background:#1e2f4a" title="Azul"></button>
                        <button onclick="formatDoc('hiliteColor', '#4a1e2a')" style="background:#4a1e2a" title="Rosa"></button>
                        <button onclick="formatDoc('hiliteColor', 'transparent')" class="nx-cor-off" title="Sem marca-texto"><i class="fa-solid fa-ban"></i></button>
                    </div>
                    <button class="nx-wide nx-danger" onclick="limparFormatacao()"><i class="fa-solid fa-eraser"></i> Limpar formatação</button>
                </section>

                <section class="nx-sec" data-p="anexos">
                    <div class="nx-row2">
                        <button class="nx-wide" onclick="ntResNovoLink()"><i class="fa-solid fa-link"></i> Link</button>
                        <button class="nx-wide" onclick="ntResNovoArquivo()"><i class="fa-solid fa-paperclip"></i> Arquivo</button>
                    </div>
                <!-- ANEXOS E LINKS DA PÁGINA (da nota que esta em foco) -->
                <div id="nt-res" class="nt-res nx-res-side hidden">
                    <div class="nt-res-head">
                        <i class="fa-solid fa-paperclip"></i><span>Anexos e links desta página</span><b id="nt-res-n"></b>
                        <span class="nt-res-btns">
                            <button type="button" onclick="ntResNovoLink()">+ Link</button>
                            <button type="button" onclick="ntResNovoArquivo()">+ Arquivo</button>
                        </span>
                    </div>
                    <div id="nt-res-form" class="nt-res-form hidden">
                        <input id="nt-res-url" class="nt-in" placeholder="Endereço do link (https://...)" maxlength="2000" onkeydown="if (event.key === 'Enter') ntResAdicionarLink(); else if (event.key === 'Escape') ntResFecharForm()">
                        <input id="nt-res-label" class="nt-in" placeholder="Nome / capa do link (opcional)" maxlength="80" onkeydown="if (event.key === 'Enter') ntResAdicionarLink(); else if (event.key === 'Escape') ntResFecharForm()">
                        <button type="button" class="nt-btn" onclick="ntResAdicionarLink()">Adicionar</button>
                        <button type="button" class="nt-btn ghost" onclick="ntResFecharForm()">Cancelar</button>
                    </div>
                    <div id="nt-res-body" class="nt-res-body" onclick="ntResClique(event)" onkeydown="ntResTecla(event)"></div>
                </div>

                </section>

                <section class="nx-sec" data-p="tarefas">
                    <div class="nx-row2">
                        <button class="nx-wide" onmousedown="event.preventDefault()" onclick="insertTaskBlock()"><i class="fa-solid fa-list-check"></i> Quadro</button>
                        <button class="nx-wide" onmousedown="event.preventDefault()" onclick="taskFromSelection()"><i class="fa-regular fa-square-check"></i> Da seleção</button>
                    </div>
                    <div class="nx-lbl">Tarefas desta página</div>
                    <div id="nx-pg-tarefas" class="nx-list"></div>
                </section>

                <section class="nx-sec" data-p="mencoes">
                    <div class="nx-tip">Digite <b>[[</b> no texto para citar outra página e <b>@</b> para citar uma tarefa.</div>
                    <div class="nx-lbl">Citada em</div>
                    <div id="nx-men-entrada" class="nx-list"></div>
                    <div class="nx-lbl">Esta página cita</div>
                    <div id="nx-men-saida" class="nx-list"></div>
                </section>

                <section class="nx-sec" data-p="captura">
                    <input id="nx-cap-input" class="nx-in" placeholder="Ex: Ligar para o dentista amanhã #pessoal !alta" maxlength="300" autocomplete="off">
                    <div id="nx-cap-prev" class="nx-chips"></div>
                    <button class="nx-wide nx-primary" onclick="nxCapturaCriar()"><i class="fa-solid fa-plus"></i> Criar tarefa</button>
                    <div class="nx-tip">
                        <b>Datas:</b> hoje, amanhã, depois de amanhã, sexta, 25/11, em 3 dias, semana que vem<br>
                        <b>Projeto:</b> #nome &nbsp; <b>Prioridade:</b> !baixa !media !alta !urgente<br>
                        <b>Repetir:</b> todo dia, dias úteis, toda segunda, todo mês, a cada 2 semanas
                    </div>
                    <div id="nx-cap-status" class="nx-tip"></div>
                </section>

                <section class="nx-sec" data-p="recorrentes">
                    <div class="nx-tip">Ao concluir uma tarefa recorrente, a próxima é criada sozinha. Defina em <b>Repetir</b> no detalhe da tarefa ou escreva "toda segunda" na captura rápida.</div>
                    <div id="nx-rec-lista" class="nx-list"></div>
                </section>

                <section class="nx-sec" data-p="modelos">
                    <div class="nx-tip">Monte do zero um projeto com as tarefas e prazos que sempre se repetem, ou o esqueleto de uma página, e reutilize quando precisar.</div>
                    <button id="nx-tpl-novo" class="nx-wide nx-primary" onclick="nxTplNovo('project')"><i class="fa-solid fa-plus"></i> Criar modelo</button>
                    <div id="nx-tpl-editor" class="nx-tpl-ed" style="display:none"></div>
                    <div class="nx-lbl">Seus modelos</div>
                    <div id="nx-tpl-lista" class="nx-list"></div>
                </section>
            </div>
        </aside>

        <!-- BARRA DE APLICATIVOS (lado direito) -->
        <div id="nx-apprail" class="nx-apprail">
            <div id="nx-rail-vault" class="nx-rail-grp">
                <button type="button" data-b="formatacao" onclick="nxAbrirPainel('formatacao')" data-tip="Formatação"><i class="fa-solid fa-font"></i></button>
                <button type="button" id="nt-res-toggle" data-b="anexos" onclick="nxAbrirPainel('anexos')" data-tip="Anexos e links"><i class="fa-solid fa-paperclip"></i><b id="nt-res-count" class="nx-rbc"></b></button>
                <button type="button" data-b="tarefas" onclick="nxAbrirPainel('tarefas')" data-tip="Tarefas da página"><i class="fa-solid fa-list-check"></i><b id="nx-rb-tarefas" class="nx-rbc"></b></button>
                <button type="button" data-b="mencoes" onclick="nxAbrirPainel('mencoes')" data-tip="Menções e backlinks"><i class="fa-solid fa-at"></i><b id="nx-rb-mencoes" class="nx-rbc"></b></button>
                <span class="nx-rail-sep"></span>
            </div>
            <button type="button" data-b="captura" onclick="nxAbrirPainel('captura')" data-tip="Captura rápida (Ctrl+Alt+N)"><i class="fa-solid fa-bolt"></i></button>
            <button type="button" data-b="recorrentes" onclick="nxAbrirPainel('recorrentes')" data-tip="Tarefas recorrentes"><i class="fa-solid fa-rotate"></i></button>
            <button type="button" data-b="modelos" onclick="nxAbrirPainel('modelos')" data-tip="Modelos"><i class="fa-solid fa-layer-group"></i></button>
            <button type="button" data-b="timeline" onclick="abrirTimeline()" data-tip="Linha do tempo"><i class="fa-solid fa-chart-gantt"></i></button>
        </div>

    </div>

    <!-- LINHA DO TEMPO (Gantt leve) -->
    <div id="timelineModal" class="nx-tl-modal hidden" onclick="if (event.target === this) fecharTimeline()">
        <div class="nx-tl-box">
            <div class="nx-tl-head">
                <span class="nx-tl-title"><i class="fa-solid fa-chart-gantt"></i> Linha do tempo</span>
                <select id="tl-proj" class="nx-in" onchange="renderTimeline()"></select>
                <label class="nx-tl-chk"><input type="checkbox" id="tl-done" onchange="renderTimeline()"> Mostrar concluídas</label>
                <span class="nx-tl-zoom">
                    <button type="button" onclick="tlZoom(-1)" title="Diminuir zoom"><i class="fa-solid fa-magnifying-glass-minus"></i></button>
                    <button type="button" onclick="tlZoom(1)" title="Aumentar zoom"><i class="fa-solid fa-magnifying-glass-plus"></i></button>
                    <button type="button" onclick="tlHoje()" title="Ir para hoje">Hoje</button>
                </span>
                <button type="button" class="nx-tl-x" onclick="fecharTimeline()" title="Fechar"><i class="fa-solid fa-xmark"></i></button>
            </div>
            <div id="tl-body" class="nx-tl-body"></div>
            <div id="tl-foot" class="nx-tl-foot"></div>
        </div>
    </div>

    <!-- PROFILE MODAL -->
    <div id="profileModal" class="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4 hidden">
        <div class="bg-[#0a0a0a] border border-[#262626] rounded-lg p-5 w-full max-w-sm space-y-4 shadow-2xl">
            <h3 class="text-sm font-bold text-white">Editar Perfil</h3>

            <div class="flex flex-col items-center justify-center gap-2 pb-1">
                <div class="w-16 h-16 rounded bg-white/5 border border-white/10 flex items-center justify-center overflow-hidden relative group cursor-pointer shadow" onclick="document.getElementById('profileAvatarInput').click()" title="Clique para escolher foto do computador">
                    <img id="modalAvatarPreview" src="" class="w-full h-full object-cover hidden" alt="Foto de Perfil">
                    <span id="modalAvatarInitials" class="text-white font-bold text-base">CA</span>
                    <div class="absolute inset-0 bg-black/60 flex flex-col items-center justify-center opacity-0 group-hover:opacity-100 transition text-white">
                        <i class="fa-solid fa-camera text-sm mb-1"></i>
                        <span class="text-[9px] font-medium">Alterar</span>
                    </div>
                </div>

                <div class="flex items-center gap-2">
                    <button type="button" onclick="document.getElementById('profileAvatarInput').click()" class="px-2.5 py-1 bg-sky-600/20 hover:bg-sky-600/30 border border-sky-500/30 text-sky-300 rounded text-xs font-semibold cursor-pointer transition flex items-center gap-1">
                        <i class="fa-solid fa-upload text-xs"></i> Carregar Foto
                    </button>
                    <button type="button" onclick="removeProfileAvatar()" id="removeAvatarBtn" class="px-2 py-1 bg-white/5 hover:bg-rose-500/20 border border-white/10 hover:border-rose-500/30 text-gray-400 hover:text-rose-300 rounded text-xs cursor-pointer transition hidden" title="Remover Foto">
                        <i class="fa-solid fa-trash-can"></i>
                    </button>
                </div>
                <input type="file" id="profileAvatarInput" accept="image/*" class="hidden" onchange="handleProfileAvatarUpload(event)">
            </div>

            <div class="space-y-2.5 text-xs">
                <div>
                    <label class="text-gray-400 uppercase font-bold block mb-1">Nome</label>
                    <input type="text" id="profileNameInput" oninput="updateModalAvatarPreview()" class="w-full p-1.5 bg-white/5 border border-white/10 rounded text-xs text-white focus:outline-none">
                </div>
                <div>
                    <label class="text-gray-400 uppercase font-bold block mb-1">Subtítulo / Função</label>
                    <input type="text" id="profileSubtitleInput" class="w-full p-1.5 bg-white/5 border border-white/10 rounded text-xs text-white focus:outline-none">
                </div>
            </div>
            <!-- Conta conectada + saída -->
            <div id="profileAccountBox" class="hidden pt-3 border-t border-[#262626] space-y-2">
                <div class="flex items-center gap-2 text-[11px] text-gray-400">
                    <i class="fa-solid fa-circle-check text-emerald-400"></i>
                    <span class="truncate">Conectado como <span id="profileAccountEmail" class="text-gray-200 font-medium"></span></span>
                </div>
                <button onclick="closeProfileModal(); openCloudModal();" class="w-full px-3 py-1.5 rounded text-xs bg-white/5 border border-white/10 text-gray-200 hover:bg-white/10 cursor-pointer transition">
                    <i class="fa-solid fa-cloud mr-1"></i> Sincronização na nuvem
                </button>
                <button onclick="sairDaNuvem()" class="w-full px-3 py-1.5 rounded text-xs bg-rose-600/15 border border-rose-500/30 text-rose-300 hover:bg-rose-600/25 cursor-pointer transition">
                    <i class="fa-solid fa-right-from-bracket mr-1"></i> Sair desta conta
                </button>
            </div>

            <div class="flex justify-end gap-2 pt-2">
                <button onclick="closeProfileModal()" class="notion-btn px-3 py-1.5 rounded text-xs text-gray-400 hover:text-white cursor-pointer">Cancelar</button>
                <button onclick="saveProfile()" class="px-3.5 py-1.5 rounded text-xs bg-[#4272c4] hover:bg-sky-500 text-white font-bold cursor-pointer transition">Salvar</button>
            </div>
        </div>
    </div>

    <!-- CATEGORY MODAL -->
    <div id="categoryModal" class="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4 hidden">
        <div class="bg-[#0a0a0a] border border-[#262626] rounded-lg p-5 w-full max-w-sm space-y-4 shadow-2xl">
            <h3 id="categoryModalTitle" class="text-sm font-bold text-white">Categoria</h3>
            <input type="hidden" id="editingCategoryId">
            <div class="space-y-3 text-xs">
                <div>
                    <label class="text-gray-400 uppercase font-bold block mb-1">Nome da Categoria</label>
                    <input type="text" id="newCategoryName" placeholder="Ex: Pessoal, Estudos..." class="w-full p-1.5 bg-white/5 border border-white/10 rounded text-xs text-white focus:outline-none">
                </div>
                <div>
                    <label class="text-gray-400 uppercase font-bold block mb-1">Escolher Ícone</label>
                    <div id="categoryIconPicker" class="grid grid-cols-6 gap-1.5 p-2 bg-white/5 rounded max-h-32 overflow-y-auto"></div>
                </div>
            </div>
            <div class="flex justify-between items-center pt-2">
                <button id="deleteCatBtn" onclick="deleteCurrentEditingCategory()" class="hidden px-2.5 py-1 rounded text-xs text-rose-400 hover:bg-rose-500/10 cursor-pointer">Excluir</button>
                <div class="flex gap-2 ml-auto">
                    <button onclick="closeCategoryModal()" class="notion-btn px-3 py-1.5 rounded text-xs text-gray-400 hover:text-white cursor-pointer">Cancelar</button>
                    <button onclick="saveCategoryModal()" class="px-3.5 py-1.5 rounded text-xs bg-[#4272c4] hover:bg-sky-500 text-white font-bold cursor-pointer transition">Salvar</button>
                </div>
            </div>
        </div>
    </div>

    <!-- PROJECT MODAL -->
    <div id="projectModal" class="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4 hidden">
        <div class="bg-[#0a0a0a] border border-[#262626] rounded-lg p-5 w-full max-w-sm space-y-4 shadow-2xl">
            <h3 id="projectModalTitle" class="text-sm font-bold text-white">Projeto</h3>
            <input type="hidden" id="editingProjectId">
            <div class="space-y-3 text-xs">
                <div>
                    <label class="text-gray-400 uppercase font-bold block mb-1">Nome do Projeto</label>
                    <input type="text" id="newProjectName" placeholder="Ex: Redesign App..." class="w-full p-1.5 bg-white/5 border border-white/10 rounded text-xs text-white focus:outline-none">
                </div>
                <div>
                    <label class="text-gray-400 uppercase font-bold block mb-1">Escolher Ícone</label>
                    <div id="projectIconPicker" class="grid grid-cols-6 gap-1.5 p-2 bg-white/5 rounded max-h-32 overflow-y-auto"></div>
                </div>
            </div>
            <div class="flex justify-between items-center pt-2">
                <button id="deleteProjBtn" onclick="deleteCurrentEditingProject()" class="hidden px-2.5 py-1 rounded text-xs text-rose-400 hover:bg-rose-500/10 cursor-pointer">Excluir</button>
                <div class="flex gap-2 ml-auto">
                    <button onclick="closeProjectModal()" class="notion-btn px-3 py-1.5 rounded text-xs text-gray-400 hover:text-white cursor-pointer">Cancelar</button>
                    <button onclick="saveProjectModal()" class="px-3.5 py-1.5 rounded text-xs bg-[#4272c4] hover:bg-sky-500 text-white font-bold cursor-pointer transition">Salvar</button>
                </div>
            </div>
        </div>
    </div>

    <!-- NOTE ICON CUSTOMIZATION MODAL -->
    <div id="noteIconModal" class="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4 hidden">
        <div class="bg-[#0a0a0a] border border-[#262626] rounded-lg p-5 w-full max-w-sm space-y-4 shadow-2xl">
            <h3 class="text-sm font-bold text-white">Personalizar Ícone da Nota</h3>
            <div class="space-y-3 text-xs">
                <div>
                    <label class="text-gray-400 uppercase font-bold block mb-1">Escolher Ícone</label>
                    <div id="noteIconPickerContainer" class="grid grid-cols-6 gap-1.5 p-2 bg-white/5 rounded max-h-36 overflow-y-auto"></div>
                </div>
                <div>
                    <label class="text-gray-400 uppercase font-bold block mb-1">Cor do Ícone</label>
                    <div id="noteIconColorPicker" class="flex flex-wrap gap-2 p-2 bg-white/5 rounded"></div>
                </div>
            </div>
            <div class="flex justify-end gap-2 pt-2">
                <button onclick="closeNoteIconModal()" class="notion-btn px-3 py-1.5 rounded text-xs text-gray-400 hover:text-white cursor-pointer">Cancelar</button>
                <button onclick="saveNoteIconModal()" class="px-3.5 py-1.5 rounded text-xs bg-[#4272c4] hover:bg-sky-500 text-white font-bold cursor-pointer transition">Salvar Ícone</button>
            </div>
        </div>
    </div>

    <!-- ================= TELA DE ENTRADA ================= -->
    <div id="loginGate" class="fixed inset-0 z-[60] bg-[#000000] hidden items-center justify-center p-6">
        <div class="w-full max-w-sm">
            <div class="flex items-center gap-3 mb-6 justify-center">
                <div class="w-10 h-10 flex items-center justify-center flex-shrink-0">
                    <img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAIAAAACACAYAAADDPmHLAAAR3ElEQVR42u2df7BdVXXHP+vdex95SZAYILUEKdYZf/Pjj1bFDo4MiIxVO6KlUwhgpTC2WqTiaC2/1DLWdiytVqoiBhgFoUEt5UcoWJyOoOjUCQ6xOqTYkgRsJQmhIT94797z7R9n7WRzuO+9c+4798e57+yZO3nv5Zxzz97ru9f6rrX3XgvqVre6Ld5mi63DkiZm6bsAzCypATCeQreovwoCz4zFc/5/MYDBxlzwBgThJ0GgkhrApP8fQAJMm1knAsyEAyExM9UAqJ7wG6lGt7b/vhxYBbwKeCVwJPACv/z/gK3AT4H/AJ40s11+X9O1QacGQHUEPwF0zCyRtBI4ATjL/30hsARoZTTADLAPeAp4ELgR+J6Z7XCN0HBt0KFuo2nnJTUdAEhaJulUSfdI2qkDLZHU9s+Mf8LvSXTdTkn3SjpN0rIALv+OiXrER8jOB8EElS3pOEk3SNoRCT0WdmeWTwyKAIanJH1V0vGZ72g6x6jbMNW9pFb0+4slfVLS1kjw011m93wtaInp6L7HJV0p6agIePs1Tt2GIPigiiWtlHSepIddcOoyk3tpseaQa4mNks6XdGhkelo1EIZr578taU9G8B2V1zoZIOyR9J2aHwzXzh+bsfOdSN33q7Uz4Ko8P7AqqHtgwsxmgp0HzgfeC6z2YE3bXbq8ajjJRANDFDDv7O34M5p+3xPAdcA1ZrbZhd8Y5/hBVe18Es3ibJspSBazz6okP7ARFPz+MKyZddzG/hbwEeANwJTPePy6orM2eA07gN3+83IPEOEBoaLaJKwZNIG9wA+AvwK+a2a7Q1SSKBxdA6CLnfeBNzNru019FXAx8HYXUOKCLCKgIPgQIdwO3AF8Dfhvv+YlwJnA24DDFvA9ikC5E7gduArYGPUJj1KKuvXkzxdl7uGe3ZL+RdLJkpZ2eYelkk6StF7SM7OQvrxEcb74Qe02DtDOz0h6SNK5kl6Ysc2BscfvsELSGkkbMs+YWWz8YJD+/NKS/Pkw+0LbLOlySauzsy920yI3sxX+LukISZdIeqwELRTHD+5btPGDOeL21y/Qnw+CD2DZLulaSa+JQDavf97l/SYkvVrSNZK2LfD9xip+UAU7P9XrDIs0VBDOVM0PqmvnGwt892bNDypq5/sA4pofVN3Ol9ivmh9U2c6XoNlqfpAZlEra+Qrzg4lRmvWVt/Ml84NLB8QPGsPufNOFYZKOqbqdL5EfNPrMD46Nxr05NOH7v8skXeizdCzsfAX4wRZJF/lZBwYOgqiDqyStlbTXX2x6nOx8ibGPFZLOLokfBNO4z8f+8IGCICP8W2dR3b3a+ctG0c6XyA9Wl8QP4ntulbRqICDwDk1IOtjRF2b99Ljb+QXyg2Yf+EE87mtdJta3CeOCD+r4ikiFzRQU/lx2vjmuK2MF+EEREMQy+HgwO6WPX4wsSaf4rO0UnPmxLftx1e18H/jBQz2eYQjadLukU6LvsH6o/mWSbvIvfjbnCyfRZ5PH0H8tdmMW46aIyKsJ/OAoSR+T9EhmzPKM77P+800uo4nSxjSQMf/5OA9RJgVUf8ev3yPpI9GzWpKWLOaDFD62SyRNRibwYjePSQFSHbyJxyUdF43vvFogz+AbkDii3kK6aVLk340brpsELgK+LOl40h2y+4CJ0lVWRRbMgIaPQccF92XSTbAHFZBPuE4um7f4sxPK2PQb2f4VTtpUwpm7Le4OjY3LV4JruLmEM4ySdLekFbHsygLASyX9PGKrCzlaFUC0wRdQVmTsYmMMBZ/dH3GIpLO6BIcWMraS9KikXy8lLpCx/ydGfutCzt9lw77PSLpT0hslLalK2HcB7t8SH8vbFxgeng0A2ySdGK/VzPV+8yHEOHB+7jDSUzULPdAQDk50SE/hLAXeCrwWuEXS54BNZqZIVVYyUVN8rtEn08uAC4EzgMN9LMNJpDKieHIZHTqLDAsDIG5TEdnI8yLzEZCGf8LJncOA9zsYrpb0NTP733DQUlJlDlpGR8E6frxtFWmOovcDL/XLguBbBYRrOa9ZWmQ25m1FGGVCen4vD1gaDsS2f14CfAq4TdK7gOVRpq9KrAYC+Dsvl/RO4Dbg0y780M8m+Y6dhdPPSQE5WT8AUKQFoXY4cGZuvpdu+vu0/f7XAWuB6yS91lVpG7AR3Q/QjN5xQtJvANcC1wOv9z61I3WfZzZ3CoKlJ3tcdnsW2AA8HnW07Z3J8z7BLLWBg4F3+Qz6lKSj3Qx0gJHwFvwdmq7u25KOBq4E/tlt/cGu7olAPl8Lgjc3EU8AD/nYjiwAwkyfBv6a9ETvvf57q6AqC/wg5O97kQdI1kt6H7DSE0ZoyHsCW6TH2GeAlZIuAO4CPgz8atTfvDM4Np0tH7v7gHeQHjefjjTDSGqA/arezDYAvw98ANgYqfmkgFloRKozAV4B/C1wq6TTgKkoc8hAdwWnXbQZYImkU4F1wN+RZiHNZi3Jq+6TSEv8BPgg8Htm9qNuY1xG68cGAgMmXRhPuR2/B7iANK3LERRL65J1GyeBNwHHA7dL+hvgJ+H8fb/cxi75CxqSjgE+BPwOB/IXFHXrsulmfkGabuZLwBbnPBPe79J5T79mTNszYbSAlpltAT5BmoDhJtLcvK3I1uc1C63Idz4EOBu4E7hU0pFOwJKy+UFk5xMX/mrgElf37wFW+DsF1d3IKfiQ6aQF7AJudtN5hZltjsYvia6tBAAsRneUcHmDa4I1wHcjhpsUBEJ8z2rgUuBOSecAh5TFD+Kdvv7MQyStcdBdRppwOhDcXux8cH8fAM4Bznd1L//eJLL3ViUAPKfDkR/fAvaY2R3O7j8MbOriNuYBWCNyGwGOBb4AfF3Sm4DJXvlBxs63gZakN5KmlfkicFzk3eR164j6F8CyCfgocLqZ3QbszsQR+p5PaGDbiYP7FjaXmNmTwOclrQf+2LXCqogfWA/8YAlwGvCbwDpJnwUe8WjcvGHlyM7H4duXR+Hbw3oM3wbSG0jtL4GvA58HHg1h73iyDKoNPKrmQAiErWlmjwIfcyL1T8AzmVhAL/zgUOB9wHrgYkkvcm2QeFi5MYudDynhZyT9CvCn/ow/cuGHZ7QKqvsw2XZ7TON04KNm9p/+PiGOMPBQ91DCqmamoOKizj8InAucB/x7xIx7DSt3gP1BGUnvBg7OhpVnCd+e7oL6Sw9Nd6IIZdHwbejDj0gTXJ5jZg+ESRBm/bDSxw01rm5mMT9oArvMbJ0HPi4lTePWjGIBeflBHIFsuEkIYeXXke7ECWYm2PmGpP3XeSg6G74tEsULYNwMXAG83cxuBnaFJfZhCn7gHGA+sxDsr/ODX0j6jIdTLwLe7Wo99rOL8IM2aTLI00mTTt4o6Woz+7mD72jnIWd71DHmIUX9+WCOtgPf9ODQz7x6STM8e1SWt0cCAMEsOElU5Db+TNJFwC3Olk8kXepsRzNzvlnZ8EEPGT2DbX+rpKv8bx/yCJ5lAJaH2ceZQlvAHuB+D91+38z2Rl7IyGUKbTJizQcoiWLt02b2HUkbnCheTJpBtBFxg4l5hGWRQMPMfoXPThxUMVPPo+oDqBS5sBs9VP0tM3sqnHdghGsNNRnRlnEbW8DTZnaDpH91MnUexbOFB40RiOWSyNvoJf1snC18LWm28C1RzCMJsYhRbSO/5y64jcFdMrOtwF8Av+2BmaejsPIMxZadFc3gIgQvqPunPbT9NuATZrYl2vjZrsIOpkpsuuziNsrMfuy+/lnAv7nwe1lf6DV8e7+Txgs8xK3IratMMugmFWpd+MFeM7tL0g+B3yVdPn1ZROby8IO86j4EmjYBnwNuMbMno53TA4/iLToAzMYPzGybpC8Cd5NuvFzjbD+ssxvFt1R1C9/eCFzt0cvK2PnKm4D5+IGr3oaZ/Rfw5+4tfIPnhpXzbEKB5+64CeHbb/kz/8zMHo32+berXhKm8gcvZgkr/4B088kfAD90geb16wM3SEhD0ucB7/FQdScTvq180YcmY9Iy/CCElb8h6X7StfaLOLAbyeaY/ZDuyvkscIOZ/U+061dVtPOLAgCxWYjDym67r3Jz8Bn3/ZMunCBwhX3uZl7jgGr59WNZ5mUsz+a7WQg2/yD/eVvOGEEH2Ob3HOSzfmxr/DQZ75YAM64RpnJyAAOm/J4ZSt6FW2uAoSgEK7qXPsz4sU9aUde5XeStBkANgLrVAKhbDYC61QCoWw2AutUAqFsNgLrVAKhbDYC61QCoWw2AutUAqFsNAKDYurj5errqIV5wU5S4Iq+c1A8A7GX+IgQizWZ1FMU2YdZtjsnkY3mUj63muVakB1RLAUC8KWIb6Q4Zm+NZAQCnkB7HTkjz69RAKD7tQ5bQxMfylAgAE3MAYIb0aHouzT0nAHxXTDhi9QRpere50BdA8HrSbB/hhVqLsTDUAoQfcgxM+xieS5qwIs9Jp6dJ0/TGMizFBGwnPRY1l50JAJgizQv4J6Rp26YZYlrXKgk+Sj87TZp/8AM+llNzzP5YHpuAHXl520S+91KDNJHhfREqNcczE+AFpDl2bpF0MrBk0GldKyT4bPrZgySdRJpJ7NM+lskc8gqmOuQW3uUyKwcA/mId0rN32zhwcmYuc5C4zXoz8I/A33tqVaKU6s3FzA+6pJmXpFeTHj5dR1qlbTIH+Q7nHJ4E7nZZWSkAcBsin7GPAHdEwEjmYa4hbdtK0qNadwGXSFrtHR6ZtO9DsvNxmvkjSNPlrQf+0McsbEufy6NKIkHfCWxyWanUswxR0aPjourX0zlLmmWrhQ2kdGycAs4rdO3ywkztWYoudfyas/plquYpHdtLafkgg8eiopG5z3sU6VzHBfQwaR6c6Yjl5/FjQ1pXI03r+g/Azc4PDnLbZ+NePHoWO/8Feks/G659lvT428Muo07f1JZ3ZLmXfA9oHcny8aOgAQZUPv7a0msGz2O7kLRK0rpZhFoECHE10cslHRkN3EKzfQ8VALNUCb0sqhKa9CD4LFhu9apkCy8U2QMIDpf0FUl7I1QWKSvbV34wLAD0wc7HYxUmzT5JayPhNwZt08LALpN0YQmojquJ7vY6xSdLmooGtde07wMBQJcqoVOSTpK0foFVQoPgk0hbflDSsoHO/G4gcFVtko6RdL2kHQuwa6Xyg0EBoI92PguWpyR9VdKx0bgP94S3dzYIZ6mkUyV9W9KejKorgx8UqjY+CAB0sfNHeDXwx0rQiMFc7JF0n6TTolnfGJn4SWSng81bKek8SQ9HHZ8ZND/oJwBmsfNrSrLzMxEQNko6X9Kh3cZ6VBczwu8vlvRJSVuHwQ/6AYAB2vnHJV0p6aiyvKJBxrcb0QA1PXrYD37wFeceXflBmQAYgp0/PjOG1Vo3iWbK0PhBHBjpEQD7nzFEO1/tyGgXWzlIfjApadJ/P7MAAM70eyb9Myw7Pz6LZEPkB5M+oGcXAMDZAUC1na8+PwjftcaFNx8AnvHikOH9XlPb+eryg62SPu5m54wCGuAMv+dy5xhJ9E5jZedt2GbBlzM7XlRpJfBO0rSur+RAWRjIv808W8qlDXwf2EpajWwZ3bdXhb/tJq1feCTwBtLNmWEZe6LHd0iAn5Kmn/2mmW13gYc6hUNLOG0johEaeLXOwA9Iy8K8l+JlYWKBJtF+hLxFpsJ9zejnPPft3zfB88vJXEdaTmazq/gmI1JHyEbILGTLszdJi0NdTFpRO5Rn7/QIhCJC7FXwiu7ZCdzuGzU2Rn2CMc073C9+sKwEfpAU5BKdAm7d4vDnxyR+UGZbnP78mMQPFtoWtz8/IvGDYyXdsMD4QS+Cr/35MeMHtZ2v+cGcdn6mtvPjwQ+SHghebecrvL4Q84N4Jre7uHlJFCLOao7azlecH9wjaecs7ttMBhgxKHZKunfc7byNIRC6rS+cQFpj+ATSM/fLeX69pDZpZbGdwIOkVUK/Z2Y7RiVuXwOgOBAs1PmTtJy0nOzLSRd53ky64ANpRo17gAdIT0D/0sx2BXWPVw4bx3EaaxsWry/47E3875OuCQ7zS7cBOz0rBz7jQ7aTZJzj9ouCxLhALerv82Z00BjhV78mGfexWXQsNpNzL/wbBJ3Uq3SLz4WsXbm6Ld72/3G4QD+URfQRAAAAAElFTkSuQmCC" alt="NEXUS" class="w-full h-full object-contain">
                </div>
                <div>
                    <div class="font-bold text-lg text-white tracking-tight leading-none">NEXUS</div>
                    <div class="text-[10px] text-[#8a8a8e]">Entre para sincronizar seus dados</div>
                </div>
            </div>

            <div class="bg-[#0a0a0a] border border-[#262626] rounded p-5 space-y-3">
                <input type="email" id="gateEmail" placeholder="seu@email.com" autocomplete="username"
                       class="w-full p-2.5 bg-[#050505] border border-[#262626] rounded text-xs text-gray-200 focus:outline-none focus:border-[#4272c4]/60">
                <input type="password" id="gatePassword" placeholder="Senha (mínimo 6 caracteres)" autocomplete="current-password"
                       class="w-full p-2.5 bg-[#050505] border border-[#262626] rounded text-xs text-gray-200 focus:outline-none focus:border-[#4272c4]/60">

                <div id="gateError" class="hidden text-[11px] text-rose-300 bg-rose-500/10 border border-rose-500/25 rounded p-2"></div>

                <button id="gateSignIn" onclick="gateEntrar()"
                        class="w-full px-3 py-2.5 rounded text-xs font-bold bg-[#4272c4] hover:bg-sky-500 text-white cursor-pointer transition">
                    Entrar
                </button>
                <button id="gateSignUp" onclick="gateCriarConta()"
                        class="w-full px-3 py-2 rounded text-xs bg-white/5 border border-white/10 text-gray-200 hover:bg-white/10 cursor-pointer transition">
                    Criar uma conta
                </button>

                <button onclick="gateUsarLocal()"
                        class="w-full text-[10px] text-gray-600 hover:text-gray-400 pt-1 cursor-pointer transition">
                    Continuar sem conta (somente neste computador)
                </button>
            </div>

            <p class="text-[10px] text-gray-600 text-center mt-4 leading-relaxed">
                Seus dados ficam isolados na sua conta.<br>Use o mesmo login em outros computadores para sincronizar.
            </p>
        </div>
    </div>

    <!-- ================= NUVEM / CONTA ================= -->
    <div id="cloudModal" class="fixed inset-0 bg-black/70 z-50 hidden items-center justify-center p-4">
        <div class="bg-[#0a0a0a] border border-[#262626] rounded w-full max-w-lg max-h-[92vh] overflow-y-auto">
            <div class="p-4 border-b border-[#262626] flex items-center justify-between">
                <span class="text-sm font-bold text-white flex items-center gap-2">
                    <i class="fa-solid fa-cloud text-[#4272c4]"></i> Sincronização na Nuvem
                </span>
                <button onclick="closeCloudModal()" class="text-gray-500 hover:text-white cursor-pointer"><i class="fa-solid fa-xmark"></i></button>
            </div>

            <div class="p-4 space-y-4">
                <!-- Estado atual -->
                <div id="cloudStatusBox" class="p-3 rounded border border-[#262626] bg-[#000000] text-xs text-gray-400">
                    Carregando...
                </div>

                <!-- Conta -->
                <div id="cloudAuthSection" class="space-y-2 pt-2 border-t border-[#262626]">
                    <span class="text-[11px] font-bold text-gray-400 uppercase">Sua conta</span>
                    <div id="cloudLoginForm" class="space-y-2">
                        <input type="email" id="cloudEmail" placeholder="seu@email.com" class="w-full p-2 bg-[#050505] border border-[#262626] rounded text-xs text-gray-200 focus:outline-none focus:border-[#4272c4]/50">
                        <input type="password" id="cloudPassword" placeholder="Senha (mínimo 6 caracteres)" class="w-full p-2 bg-[#050505] border border-[#262626] rounded text-xs text-gray-200 focus:outline-none focus:border-[#4272c4]/50">
                        <div class="flex items-center gap-2">
                            <button onclick="entrarNaNuvem()" class="notion-btn flex-1 px-3 py-1.5 rounded text-xs bg-[#4272c4]/20 border border-[#4272c4]/40 text-sky-200 hover:bg-[#4272c4]/30 cursor-pointer">
                                <i class="fa-solid fa-right-to-bracket mr-1"></i> Entrar
                            </button>
                            <button onclick="criarContaNaNuvem()" class="notion-btn flex-1 px-3 py-1.5 rounded text-xs bg-white/5 border border-white/10 text-gray-200 hover:bg-white/10 cursor-pointer">
                                <i class="fa-solid fa-user-plus mr-1"></i> Criar conta
                            </button>
                        </div>
                    </div>
                    <div id="cloudLoggedBox" class="hidden space-y-2">
                        <button onclick="sairDaNuvem()" class="notion-btn w-full px-3 py-1.5 rounded text-xs bg-rose-600/15 border border-rose-500/30 text-rose-300 hover:bg-rose-600/25 cursor-pointer">
                            <i class="fa-solid fa-right-from-bracket mr-1"></i> Sair desta conta
                        </button>
                    </div>
                </div>

                <!-- Passo 3: sincronizar -->
                <div id="cloudSyncSection" class="space-y-2 pt-2 border-t border-[#262626]">
                    <span class="text-[11px] font-bold text-gray-400 uppercase">Sincronizar agora</span>
                    <div class="flex items-center gap-2">
                        <button onclick="enviarParaNuvem()" class="notion-btn flex-1 px-3 py-1.5 rounded text-xs bg-white/5 border border-white/10 text-gray-200 hover:bg-white/10 cursor-pointer" title="Sobrescreve a nuvem com o que está nesta máquina">
                            <i class="fa-solid fa-cloud-arrow-up mr-1"></i> Enviar
                        </button>
                        <button onclick="baixarDaNuvem()" class="notion-btn flex-1 px-3 py-1.5 rounded text-xs bg-white/5 border border-white/10 text-gray-200 hover:bg-white/10 cursor-pointer" title="Substitui esta máquina pelo que está na nuvem">
                            <i class="fa-solid fa-cloud-arrow-down mr-1"></i> Baixar
                        </button>
                    </div>
                    <p class="text-[10px] text-gray-600 leading-relaxed">
                        No dia a dia isso é automático. Use estes botões só para resolver um conflito,
                        escolhendo qual lado deve prevalecer.
                    </p>
                </div>
            </div>
        </div>
    </div>

    <!-- ================= ATUALIZACAO ================= -->
    <div id="updToast" class="hidden" role="alert" aria-live="polite">
        <div class="upd-toast-head">
            <span class="upd-toast-ico"><i class="fa-solid fa-circle-arrow-up"></i></span>
            <div class="upd-toast-txt">
                <div class="upd-toast-title">Nova versão <b id="updToastVer"></b> disponível</div>
                <div class="upd-toast-sub" id="updToastSub"></div>
            </div>
            <button type="button" class="upd-toast-x" onclick="dispensarAvisoUpdate()" title="Fechar" aria-label="Fechar"><i class="fa-solid fa-xmark"></i></button>
        </div>
        <div id="updToastNotes" class="upd-toast-notes hidden"></div>
        <div id="updToastProg" class="hidden">
            <div class="upd-toast-bar"><span id="updToastBar"></span></div>
            <div class="upd-toast-sub" id="updToastPhase">Preparando...</div>
        </div>
        <div class="upd-toast-actions" id="updToastActions">
            <button type="button" class="upd-btn-main" id="updToastInstall" onclick="instalarDoAviso()"><i class="fa-solid fa-download"></i> Instalar</button>
            <button type="button" class="upd-btn" onclick="dispensarAvisoUpdate()">Depois</button>
            <button type="button" class="upd-btn upd-btn-link" id="updToastNotesBtn" onclick="alternarNotasDoAviso()"><i class="fa-regular fa-file-lines"></i> Notas da atualização</button>
        </div>
    </div>

    <div id="updateModal" class="fixed inset-0 bg-black/70 z-[60] hidden items-center justify-center p-4">
        <div class="bg-[#0a0a0a] border border-[#262626] rounded w-full max-w-lg max-h-[92vh] overflow-y-auto">
            <div class="p-4 border-b border-[#262626] flex items-center justify-between">
                <span class="text-sm font-bold text-white flex items-center gap-2">
                    <i class="fa-solid fa-cloud-arrow-down text-[#4272c4]"></i> Atualizacao do NEXUS
                </span>
                <button onclick="fecharUpdateModal()" class="text-gray-500 hover:text-white cursor-pointer"><i class="fa-solid fa-xmark"></i></button>
            </div>

            <div class="p-4 space-y-4">
                <div id="updStatusBox" class="p-3 rounded border border-[#262626] bg-[#000000] text-xs text-gray-400">
                    Verificando...
                </div>

                <div id="updNotesBox" class="hidden">
                    <span class="text-[11px] font-bold text-gray-400 uppercase">O que mudou</span>
                    <pre id="updNotes" class="mt-1 p-3 rounded border border-[#262626] bg-[#050505] text-[11px] text-gray-300 whitespace-pre-wrap font-sans leading-relaxed max-h-40 overflow-y-auto"></pre>
                </div>

                <div id="updProgressBox" class="hidden space-y-1.5">
                    <div class="h-2 w-full rounded bg-[#050505] border border-[#262626] overflow-hidden">
                        <div id="updBar" class="h-full bg-[#4272c4] transition-all duration-300" style="width:0%"></div>
                    </div>
                    <div class="flex items-center justify-between text-[10px] text-gray-500 font-mono">
                        <span id="updPhase">-</span><span id="updPct">0%</span>
                    </div>
                </div>

                <div class="flex items-center gap-2 pt-2 border-t border-[#262626]">
                    <button id="updBtnCheck" onclick="verificarAtualizacao(true)" class="notion-btn flex-1 px-3 py-1.5 rounded text-xs bg-white/5 border border-white/10 text-gray-200 hover:bg-white/10 cursor-pointer">
                        <i class="fa-solid fa-rotate mr-1"></i> Verificar agora
                    </button>
                    <button id="updBtnInstall" onclick="instalarAtualizacao()" class="notion-btn flex-1 px-3 py-1.5 rounded text-xs bg-[#4272c4]/20 border border-[#4272c4]/40 text-sky-200 hover:bg-[#4272c4]/30 cursor-pointer hidden">
                        <i class="fa-solid fa-download mr-1"></i> Baixar e instalar
                    </button>
                </div>

                <p class="text-[10px] text-gray-600 leading-relaxed">
                    O NEXUS confere a assinatura SHA-256 do arquivo antes de instalar.
                    Se a conferencia falhar, o download e descartado e nada e executado.
                    Seus dados e sua conta nao sao afetados pela atualizacao.
                </p>
                <p id="updDiag" class="text-[9px] text-gray-700 font-mono leading-relaxed break-all"></p>
            </div>
        </div>
    </div>

    <!-- ================= CENTRAL DE NOTIFICAÇÕES E PRAZOS ================= -->
    <div id="linkModal" class="fixed inset-0 bg-black/60 z-[70] hidden items-center justify-center p-4" onclick="if(event.target===this)fecharLinkModal()">
        <div class="bg-[#0a0a0a] border border-[#262626] rounded-lg w-full max-w-sm shadow-2xl">
            <div class="px-4 py-3 border-b border-[#262626] bg-[#1e1e1e] text-sm font-bold text-white"><i class="fa-solid fa-link mr-2 text-sky-400"></i>Link</div>
            <div class="p-4 space-y-2">
                <input id="linkUrlInput" type="text" placeholder="https://..." class="w-full bg-[#050505] border border-[#262626] rounded px-2.5 py-1.5 text-xs text-gray-200 focus:outline-none focus:border-[#4272c4]">
                <div class="text-[10px] text-gray-500">Selecione um texto antes para transformá-lo em link. Deixe vazio para remover o link.</div>
            </div>
            <div class="px-4 py-2.5 border-t border-[#262626] flex justify-end gap-2">
                <button onclick="fecharLinkModal()" class="text-xs text-gray-400 hover:text-white px-2.5 py-1 cursor-pointer">Cancelar</button>
                <button onclick="confirmarLink()" class="text-xs text-white px-3 py-1 rounded bg-[#4272c4] hover:bg-[#5282d4] cursor-pointer">Aplicar</button>
            </div>
        </div>
    </div>

    <div id="taskPeekModal" class="fixed inset-0 bg-black/60 z-[70] hidden items-center justify-center p-4" onclick="if(event.target===this)closeTaskPeek()">
        <div class="bg-[#0a0a0a] border border-[#262626] rounded-lg w-full max-w-sm max-h-[80vh] flex flex-col overflow-hidden shadow-2xl">
            <div class="px-4 py-3 border-b border-[#262626] bg-[#1e1e1e] flex items-start justify-between gap-3">
                <div id="taskPeekTitle" class="text-sm font-bold text-white break-words min-w-0"></div>
                <button onclick="closeTaskPeek()" class="text-gray-400 hover:text-white cursor-pointer flex-shrink-0" title="Fechar"><i class="fa-solid fa-xmark"></i></button>
            </div>
            <div id="taskPeekBody" class="p-4 overflow-y-auto space-y-3 text-xs text-gray-300"></div>
            <div class="px-4 py-2.5 border-t border-[#262626] flex justify-end">
                <button id="taskPeekOpen" class="text-xs text-sky-400 hover:text-white px-2.5 py-1 rounded bg-sky-500/10 hover:bg-sky-500/20 border border-sky-500/20 cursor-pointer"><i class="fa-solid fa-arrow-up-right-from-square mr-1"></i>Abrir tarefa completa</button>
            </div>
        </div>
    </div>

    <div id="notifModal" class="nx-notif hidden">
        <div class="nx-notif-head"><span>Central de Notificações de Prazos</span><span id="notifTotalBadge" class="nx-notif-count">0</span></div>
        <div id="notificationList" class="nx-notif-list"></div>
        <div class="nx-notif-foot">
            <button onclick="testarNotificacaoWindows()" title="Enviar uma notificação de teste ao Windows"><i class="fa-regular fa-bell"></i> Testar aviso</button>
            <button onclick="checkDeadlinesAndNotify(true)" title="Verificar os prazos agora"><i class="fa-solid fa-rotate-right"></i> Atualizar</button>
        </div>
    </div>

    <div id="taskDetailPopover" class="nx-sidepanel" popover="auto" role="dialog" aria-labelledby="taskDetailLabel"></div>
    <div id="toastContainer" class="fixed bottom-4 right-4 z-50 flex flex-col gap-2 pointer-events-none"></div>

    <script>
        let state = { categories: [], projects: [], tasks: [], notepad: [], userProfile: {} };
        let appMode = 'tasks';
        let currentFilter = 'myday';
        let currentViewMode = 'list';
        let selectedTaskId = null;
        let selectedNoteId = null;
        let saveStateTimeout = null;
        let tempProfileAvatar = null;
        
        // CRITICAL DATABASE LOAD & INITIALIZATION GUARDS
        let isLoadedFromDisk = false;
        let isInitializing = false;
        let dbBlocked = false;          // leitura falhou -> proibido gravar
        let dbBlockedReason = '';
        let bootFallbackRendered = false;
        let reconexaoTimer = null;

        /* A ponte do pywebview pode demorar bem mais que o previsto em máquinas
           lentas ou no primeiro arranque. Em vez de travar o app numa mensagem
           de erro, seguimos sondando: quando a API aparecer, o banco carrega
           sozinho e a gravação é reabilitada. */
        function aguardarPonteEmSegundoPlano() {
            if (reconexaoTimer) return;
            reconexaoTimer = setInterval(() => {
                if (isLoadedFromDisk) { clearInterval(reconexaoTimer); reconexaoTimer = null; return; }
                if (window.pywebview && window.pywebview.api &&
                    typeof window.pywebview.api.load_state_from_disk === 'function') {
                    clearInterval(reconexaoTimer); reconexaoTimer = null;
                    esconderAvisoConexao();
                    dbBlocked = false;
                    isInitializing = false;
                    initNativeApp();
                }
            }, 500);
        }

        function tentarReconectarAgora() {
            if (isLoadedFromDisk) return;
            dbBlocked = false;
            isInitializing = false;
            esconderAvisoConexao();
            setDbPathLabel("Conectando ao backend...", true);
            initNativeApp();
        }

        function mostrarAvisoConexao() {
            let el = document.getElementById('aviso-conexao');
            if (!el) {
                el = document.createElement('div');
                el.id = 'aviso-conexao';
                el.style.cssText = "position:fixed;left:50%;transform:translateX(-50%);bottom:18px;z-index:9999;" +
                    "background:#2a1f1f;border:1px solid #f43f5e66;color:#fda4af;padding:10px 14px;border-radius:6px;" +
                    "font-size:12px;display:flex;align-items:center;gap:12px;box-shadow:0 6px 24px #0008;max-width:92vw";
                el.innerHTML = '<span>Conectando ao backend... a gravação está desativada até o banco carregar.</span>' +
                    '<button id="btn-reconectar" style="background:#f43f5e22;border:1px solid #f43f5e66;color:#fda4af;' +
                    'padding:4px 10px;border-radius:4px;cursor:pointer;font-size:11px;font-weight:600">Tentar agora</button>';
                document.body.appendChild(el);
                el.querySelector('#btn-reconectar').addEventListener('click', tentarReconectarAgora);
            }
            el.style.display = 'flex';
        }

        function esconderAvisoConexao() {
            const el = document.getElementById('aviso-conexao');
            if (el) el.style.display = 'none';
        }

        // MULTI-SELECTION STATE
        let selectedTaskIds = new Set();
        let selectedCategoryIds = new Set();
        let selectedProjectIds = new Set();
        let selectedNoteIds = new Set();

        let selectedCategoryIcon = 'fa-regular fa-folder';
        let selectedProjectIcon = 'fa-solid fa-folder-tree';
        let tempNoteIcon = 'fa-regular fa-file-lines';

        const AVAILABLE_ICONS = [
            'fa-regular fa-file-lines', 'fa-regular fa-folder', 'fa-solid fa-folder-tree', 'fa-solid fa-briefcase',
            'fa-regular fa-star', 'fa-solid fa-code', 'fa-solid fa-rocket', 'fa-regular fa-lightbulb',
            'fa-solid fa-book', 'fa-solid fa-bullseye', 'fa-solid fa-layer-group', 'fa-solid fa-tag',
            'fa-solid fa-gear', 'fa-solid fa-chart-line', 'fa-solid fa-laptop-code', 'fa-regular fa-compass'
        ];

        function sanitizeState() {
            if (!state || typeof state !== 'object') state = { categories: [], projects: [], tasks: [], notepad: [], userProfile: {} };
            if (!Array.isArray(state.categories)) state.categories = [];
            if (!Array.isArray(state.projects)) state.projects = [];
            if (!Array.isArray(state.tasks)) state.tasks = [];
            if (!Array.isArray(state.notepad)) state.notepad = [];
            if (!Array.isArray(state.templates)) state.templates = [];
            if (!state.userProfile || typeof state.userProfile !== 'object') state.userProfile = { name: "", subtitle: "", avatar: null };

            // Lista vazia e um estado VALIDO: nao recria a categoria de exemplo.

            state.tasks.forEach((t, idx) => {
                if (!t.id) t.id = 'task-' + Date.now() + '-' + idx;
                if (!t.title) t.title = t.nome || t.texto || 'Tarefa sem título';
                if (t.progress === undefined) t.progress = (t.completed || t.concluida) ? 100 : 0;
                if (!t.priority) t.priority = 'Média';
                if (!t.categoryId && state.categories.length > 0) t.categoryId = state.categories[0].id;
                if (!Array.isArray(t.steps)) t.steps = [];
                if (!Array.isArray(t.attachments)) t.attachments = [];
                if (t.isMyDay === undefined) t.isMyDay = true;
                normalizarDatasDaTarefa(t);
            });
            state.notepad.forEach(n => { if (n && typeof n.createdAt !== 'string') n.createdAt = new Date().toISOString(); });

            // Vault vazio e um estado VALIDO: nao recria a nota de exemplo.
        }

        /* =====================================================================
           QUADRO DE TAREFAS NO VAULT
           A pagina guarda so um marcador <div data-nx-tasks="1">; as tarefas
           vivem em state.tasks (task.noteId = nota). Assim a mesma tarefa
           aparece na aba Tarefas e na pagina, sempre sincronizada.
           ===================================================================== */
        function _editorDaNota(noteId) {
            return Array.from(document.querySelectorAll('.note-editor')).find(ed => {
                const p = ensureLayout().panes[Number(ed.dataset.pane)];
                return p && p.active === noteId;
            });
        }
        function _notaDoEditor(ed) {
            const p = ensureLayout().panes[Number(ed.dataset.pane)];
            return p && p.active;
        }

        function hidratarQuadroDeTarefas(ed, noteId) {
            const blocos = ed.querySelectorAll('[data-nx-tasks]');
            blocos.forEach((b, i) => { if (i > 0) b.remove(); });          // um quadro por pagina
            const b = blocos[0];
            if (!b) return;
            b.classList.add('nx-taskblock');
            b.setAttribute('contenteditable', 'false');
            b.dataset.note = noteId;
            if (!b.querySelector('.nx-tb-list')) {
                b.innerHTML = `
                    <div class="nx-tb-head">
                        <span class="nx-tb-grip" title="Arraste para mover o quadro na página"><i class="fa-solid fa-grip-vertical"></i></span>
                        <i class="fa-solid fa-list-check"></i><span>Tarefas desta página</span><b class="nx-tb-count"></b>
                        <span class="nx-tb-mv" data-nx-act="up" title="Mover para cima"><i class="fa-solid fa-chevron-up"></i></span>
                        <span class="nx-tb-mv" data-nx-act="down" title="Mover para baixo"><i class="fa-solid fa-chevron-down"></i></span>
                    </div>
                    <div class="nx-tb-list"></div>
                    <div class="nx-tb-add">
                        <input type="text" class="nx-tb-input" placeholder="Nova tarefa... (Enter)" maxlength="300">
                        <select class="nx-tb-projsel" title="Projeto da nova tarefa"></select>
                        <button type="button" class="nx-tb-addbtn" data-nx-act="add">Adicionar</button>
                        <button type="button" class="nx-tb-linkbtn" data-nx-act="search" title="Vincular uma tarefa que já existe"><i class="fa-solid fa-magnifying-glass"></i></button>
                    </div>
                    <div class="nx-tb-search" style="display:none">
                        <input type="text" class="nx-tb-search-input" placeholder="Buscar nas tarefas existentes...">
                        <div class="nx-tb-results"></div>
                    </div>`;
            }
            renderListaDoQuadro(b);
        }

        function _chipProjeto(t) {
            const proj = t.projectId && state.projects.find(p => p.id === t.projectId);
            return proj
                ? `<span class="nx-tb-proj" data-nx-act="proj" title="Projeto: ${escapeHtml(proj.name)} (clique para trocar)"><i class="${escapeHtml(proj.icon || 'fa-solid fa-folder-tree')}"></i>${escapeHtml(proj.name)}</span>`
                : `<span class="nx-tb-proj vazio" data-nx-act="proj" title="Definir projeto">+ projeto</span>`;
        }

        function _opcoesProjeto(sel) {
            const atual = sel.value;
            sel.innerHTML = '<option value="">Sem projeto</option>' +
                state.projects.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join('');
            sel.value = state.projects.some(p => p.id === atual) ? atual : '';
        }

        function renderListaDoQuadro(b) {
            const noteId = b.dataset.note;
            const lista = state.tasks.filter(t => t.noteId === noteId);
            const feitas = lista.filter(t => (Number(t.progress) || 0) >= 100).length;
            const cnt = b.querySelector('.nx-tb-count');
            if (cnt) cnt.textContent = lista.length ? `${feitas}/${lista.length}` : '';
            const ps = b.querySelector('.nx-tb-projsel');
            if (ps && document.activeElement !== ps) _opcoesProjeto(ps);
            const alvo = b.querySelector('.nx-tb-list');
            if (!alvo || alvo.querySelector('.nx-tb-edit, .nx-tb-rowproj')) return;   // nao atropela uma edicao em curso
            alvo.innerHTML = lista.length ? lista.map(t => {
                const done = (Number(t.progress) || 0) >= 100;
                return `<div class="nx-tb-row ${done ? 'done' : ''}" data-id="${escapeHtml(t.id)}">
                    <span class="nx-tb-check" data-nx-act="toggle" title="Concluir / reabrir">${done ? '<i class="fa-solid fa-check"></i>' : ''}</span>
                    <span class="nx-tb-title" data-nx-act="view" title="Clique para visualizar">${escapeHtml(t.title || '')}</span>
                    ${_chipProjeto(t)}
                    <span class="nx-tb-act" data-nx-act="edit" title="Editar"><i class="fa-solid fa-pencil"></i></span>
                    <span class="nx-tb-act" data-nx-act="unlink" title="Remover da página (a tarefa continua na aba Tarefas)"><i class="fa-solid fa-link-slash"></i></span>
                    <span class="nx-tb-act del" data-nx-act="del" title="Excluir tarefa"><i class="fa-regular fa-trash-can"></i></span>
                </div>`;
            }).join('') : '<div class="nx-tb-empty">Nenhuma tarefa ainda.</div>';
            if (b.querySelector('.nx-tb-search-input') && b.querySelector('.nx-tb-search').style.display !== 'none') _resultadosBusca(b);
        }

        function atualizarQuadrosDeTarefas() {
            document.querySelectorAll('.nx-taskblock').forEach(renderListaDoQuadro);
        }

        function criarTarefaDaNota(noteId, titulo, notas, projectId) {
            titulo = String(titulo || '').trim().slice(0, 300);
            if (!titulo) return null;
            const t = {
                id: 'task-' + Date.now() + '-' + Math.floor(Math.random() * 1000),
                title: titulo, notes: String(notas || '').trim(), noteId,
                categoryId: (state.categories[0] && state.categories[0].id) || null,
                projectId: (projectId && state.projects.some(p => p.id === projectId)) ? projectId : null,
                priority: 'Média', progress: 0, isStarred: false, isMyDay: false, dueDate: '',
                steps: [], links: [], attachments: [], createdAt: new Date().toISOString()
            };
            state.tasks.unshift(t);
            saveState(true, true);
            renderAll();
            return t;
        }

        function _garantirQuadro(ed) {
            let b = ed.querySelector('[data-nx-tasks]');
            if (!b) {
                b = document.createElement('div');
                b.setAttribute('data-nx-tasks', '1');
                ed.appendChild(b);
                const p = document.createElement('p'); p.innerHTML = '<br>'; ed.appendChild(p);
                hidratarQuadroDeTarefas(ed, _notaDoEditor(ed));
                onPaneInput(Number(ed.dataset.pane));                     // grava o marcador na nota
            }
            return ed.querySelector('.nx-taskblock');
        }

        function insertTaskBlock() {
            const ed = getFocusedEditor();
            if (!ed || !_notaDoEditor(ed)) { showToast('Abra uma nota do Vault primeiro.'); return; }
            const jaTinha = !!ed.querySelector('[data-nx-tasks]');
            const b = _garantirQuadro(ed);
            if (!b) return;
            if (b.scrollIntoView) b.scrollIntoView({ block: 'center', behavior: 'smooth' });
            const inp = b.querySelector('.nx-tb-input'); if (inp) inp.focus();
            if (jaTinha) showToast('Esta página já tem um quadro de tarefas.');
        }

        function _textoSelecionadoNoEditor() {
            const sel = window.getSelection();
            if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
            const no = sel.anchorNode && (sel.anchorNode.nodeType === 1 ? sel.anchorNode : sel.anchorNode.parentElement);
            const ed = no && no.closest && no.closest('.note-editor');
            if (!ed || no.closest('.nx-taskblock')) return null;
            const texto = sel.toString().replace(/\u00a0/g, ' ').trim();
            return texto ? { ed, texto } : null;
        }

        /* Converte o trecho selecionado em codigo: uma linha vira <code> inline,
           varias linhas viram bloco <pre><code>. Sem cores de sintaxe, so a fonte mono. */
        function codeFromSelection() {
            const sel = window.getSelection();
            const no0 = sel && sel.anchorNode && (sel.anchorNode.nodeType === 1 ? sel.anchorNode : sel.anchorNode.parentElement);
            const ed = no0 && no0.closest && no0.closest('.note-editor');
            if (!ed || no0.closest('.nx-taskblock')) { showToast('Selecione um trecho de texto na nota primeiro.'); return; }
            const jaCodigo = no0.closest('pre, code');
            if (jaCodigo && ed.contains(jaCodigo)) {                       // alterna: volta a texto comum
                const bloco = jaCodigo.closest('pre') || jaCodigo;
                const p = document.createElement(bloco.tagName === 'PRE' ? 'p' : 'span');
                p.textContent = bloco.textContent;
                bloco.replaceWith(p);
                onPaneInput(Number(ed.dataset.pane));
                return;
            }
            if (sel.isCollapsed) { showToast('Selecione um trecho de texto na nota primeiro.'); return; }
            const texto = sel.toString().replace(/\u00a0/g, ' ');
            if (!texto.trim()) return;
            const rg = sel.getRangeAt(0);
            const prox = rg.endContainer.nodeType === 3 ? rg.endContainer.nodeValue.charAt(rg.endOffset) : '';
            const sufixo = /[\s\u00a0]/.test(prox) ? '' : '&nbsp;';
            ed.focus();
            const html = /\n/.test(texto.replace(/\n+$/, ''))
                ? `<pre><code>${escapeHtml(texto.replace(/\n+$/, ''))}</code></pre><p><br></p>`
                : `<code>${escapeHtml(texto.trim())}</code>${sufixo}`;
            document.execCommand('insertHTML', false, html);
            const fab = document.getElementById('nx-sel-fab'); if (fab) fab.style.display = 'none';
            onPaneInput(Number(ed.dataset.pane));
        }

        function taskFromSelection() {
            const r = _textoSelecionadoNoEditor();
            if (!r) { showToast('Selecione um trecho de texto na nota primeiro.'); return; }
            const noteId = _notaDoEditor(r.ed);
            if (!noteId) return;
            const linhas = r.texto.split(/\n+/).map(x => x.trim()).filter(Boolean);
            const t = criarTarefaDaNota(noteId, linhas[0], linhas.slice(1).join('\n'));
            if (!t) return;
            _garantirQuadro(r.ed);
            const fab = document.getElementById('nx-sel-fab'); if (fab) fab.style.display = 'none';
            showToast('Tarefa criada a partir do texto.');
        }

        /* ---------------- Anexos e links de cada pagina do Vault ----------------
           note.resources = [{ id, type: 'link' | 'file', url, name, label }]
           label e a "capa": o nome curto exibido no lugar da URL/arquivo. */
        let ntResAberto = true, ntResEditId = null;
        try { ntResAberto = localStorage.getItem('nx-res-open') !== '0'; } catch (e) { }
        const _ntEl = id => document.getElementById(id);

        function ntResNota() { return (selectedNoteId && state.notepad.find(n => n.id === selectedNoteId)) || null; }
        function ntResLista(n) { if (!Array.isArray(n.resources)) n.resources = []; return n.resources; }
        function ntResHost(u) { try { return new URL(u).hostname.replace(/^www\./, ''); } catch (e) { return u; } }
        function ntResTitulo(r) { return (r.label && r.label.trim()) || (r.type === 'file' ? (r.name || r.url) : ntResHost(r.url)); }
        function ntResUrlOk(bruto) {
            let u = String(bruto || '').trim();
            if (!u) return null;
            if (!/^[a-z][a-z0-9+.-]*:/i.test(u)) u = 'https://' + u;
            try { const x = new URL(u); return (x.protocol === 'http:' || x.protocol === 'https:') ? x.href : null; } catch (e) { return null; }
        }
        function ntResSalvar() { saveState(true, true); ntResRender(); }

        function ntResRender() {
            const box = _ntEl('nt-res'); if (!box) return;
            const n = ntResNota();
            const lista = n && Array.isArray(n.resources) ? n.resources : [];
            const cnt = _ntEl('nt-res-count'); if (cnt) cnt.textContent = lista.length || '';
            const tg = _ntEl('nt-res-toggle'); if (tg) tg.style.opacity = n ? '1' : '.45';
            if (!n || !ntResAberto) { box.classList.add('hidden'); return; }
            box.classList.remove('hidden');
            _ntEl('nt-res-n').textContent = lista.length ? '(' + lista.length + ')' : '';
            const corpo = _ntEl('nt-res-body');
            if (corpo.querySelector('.nt-in') && ntResEditId && lista.some(r => r.id === ntResEditId)) return;   // nao atropela uma edicao em curso
            if (ntResEditId && !lista.some(r => r.id === ntResEditId)) ntResEditId = null;
            corpo.innerHTML = lista.length ? lista.map(r => {
                const ehArq = r.type === 'file';
                if (r.id === ntResEditId) {
                    return `<div class="nt-chip edit ${ehArq ? 'file' : ''}" data-id="${escapeHtml(r.id)}">
                        <input class="nt-in" data-campo="label" maxlength="80" placeholder="Nome / capa" value="${escapeHtml(r.label || '')}">
                        ${ehArq ? '' : `<input class="nt-in" data-campo="url" maxlength="2000" placeholder="https://..." value="${escapeHtml(r.url)}">`}
                        <button type="button" class="nt-btn" data-act="salvar">Salvar</button>
                        <button type="button" class="nt-btn ghost" data-act="cancelar">Cancelar</button>
                    </div>`;
                }
                const dica = ehArq ? r.url : r.url;
                return `<div class="nt-chip ${ehArq ? 'file' : ''}" data-id="${escapeHtml(r.id)}">
                    <span class="nt-chip-main" data-act="abrir" title="${escapeHtml(dica)}"><i class="${ehArq ? 'fa-solid fa-file' : 'fa-solid fa-link'}"></i><span class="nt-chip-t">${escapeHtml(ntResTitulo(r))}</span></span>
                    <span class="nt-chip-b" data-act="editar" title="Editar nome${ehArq ? '' : ' e endereço'}"><i class="fa-solid fa-pencil"></i></span>
                    <span class="nt-chip-b del" data-act="remover" title="Remover"><i class="fa-solid fa-xmark"></i></span>
                </div>`;
            }).join('') : '<div class="nt-res-empty">Nenhum anexo ou link nesta página. Use + Link ou + Arquivo.</div>';
            if (ntResEditId) { const i = corpo.querySelector('.nt-in'); if (i) { i.focus(); i.select(); } }
        }

        function ntResAbrirPainel() {
            ntResAberto = true;
            try { localStorage.setItem('nx-res-open', '1'); } catch (e) { }
            ntResRender();
        }
        function ntResToggle() {
            if (!ntResNota()) { showToast('Abra uma nota do Vault primeiro.'); return; }
            ntResAberto = !ntResAberto;
            try { localStorage.setItem('nx-res-open', ntResAberto ? '1' : '0'); } catch (e) { }
            ntResRender();
        }
        function ntResNovoLink() {
            if (!ntResNota()) { showToast('Abra uma nota do Vault primeiro.'); return; }
            ntResAbrirPainel();
            _ntEl('nt-res-form').classList.remove('hidden');
            const u = _ntEl('nt-res-url'); if (u) u.focus();
        }
        function ntResFecharForm() {
            _ntEl('nt-res-form').classList.add('hidden');
            _ntEl('nt-res-url').value = ''; _ntEl('nt-res-label').value = '';
        }
        function ntResAdicionarLink() {
            const n = ntResNota(); if (!n) return;
            const url = ntResUrlOk(_ntEl('nt-res-url').value);
            if (!url) { showToast('Endereço inválido. Use um link http ou https.'); _ntEl('nt-res-url').focus(); return; }
            ntResLista(n).push({ id: 'res-' + Date.now() + '-' + Math.floor(Math.random() * 1000), type: 'link', url, label: _ntEl('nt-res-label').value.trim().slice(0, 80) });
            ntResFecharForm();
            ntResSalvar();
        }
        function ntResNovoArquivo() {
            const n = ntResNota();
            if (!n) { showToast('Abra uma nota do Vault primeiro.'); return; }
            const api = window.pywebview && window.pywebview.api;
            if (!api || !api.pick_file_native) { showToast('Anexar arquivos só funciona no aplicativo desktop.'); return; }
            ntResAbrirPainel();
            api.pick_file_native().then(r => {
                if (!r || r.status !== 'success') return;
                const alvo = state.notepad.find(x => x.id === n.id);
                if (!alvo) return;
                ntResLista(alvo).push({ id: 'res-' + Date.now() + '-' + Math.floor(Math.random() * 1000), type: 'file', url: r.path, name: r.name, label: '' });
                ntResSalvar();
            });
        }
        function ntResAbrir(r) {
            const api = window.pywebview && window.pywebview.api;
            if (!api || !api.open_external_target) return;
            api.open_external_target(r.url).then(res => { if (res && res.status === 'error') showToast(res.message || 'Não foi possível abrir.'); });
        }
        function ntResSalvarEdicao(corpo, id) {
            const n = ntResNota(); if (!n) return;
            const r = ntResLista(n).find(x => x.id === id); if (!r) return;
            const lab = corpo.querySelector('[data-campo="label"]');
            const url = corpo.querySelector('[data-campo="url"]');
            if (url) {
                const ok = ntResUrlOk(url.value);
                if (!ok) { showToast('Endereço inválido. Use um link http ou https.'); url.focus(); return; }
                r.url = ok;
            }
            r.label = lab ? lab.value.trim().slice(0, 80) : '';
            ntResEditId = null;
            ntResSalvar();
        }
        function ntResClique(e) {
            const alvo = e.target.closest && e.target.closest('[data-act]');
            const chip = alvo && alvo.closest('.nt-chip');
            if (!alvo || !chip) return;
            const n = ntResNota(); if (!n) return;
            const id = chip.dataset.id;
            const r = ntResLista(n).find(x => x.id === id); if (!r) return;
            const act = alvo.dataset.act;
            if (act === 'abrir') ntResAbrir(r);
            else if (act === 'editar') { ntResEditId = id; _ntEl('nt-res-body').innerHTML = ''; ntResRender(); }
            else if (act === 'cancelar') { ntResEditId = null; ntResRender(); }
            else if (act === 'salvar') ntResSalvarEdicao(_ntEl('nt-res-body'), id);
            else if (act === 'remover') {
                if (!confirm('Remover este ' + (r.type === 'file' ? 'arquivo' : 'link') + ' da página? (o arquivo original não é apagado)')) return;
                n.resources = ntResLista(n).filter(x => x.id !== id);
                ntResSalvar();
            }
        }
        function ntResTecla(e) {
            if (!ntResEditId) return;
            if (e.key === 'Enter') { e.preventDefault(); ntResSalvarEdicao(_ntEl('nt-res-body'), ntResEditId); }
            else if (e.key === 'Escape') { ntResEditId = null; ntResRender(); }
        }

        function abrirNotaDaTarefa(noteId) {
            if (appMode !== 'notepad') switchAppMode('notepad');
            selectNote(noteId);
        }

        /* Cliques do quadro (delegados: o conteudo e remontado a cada atualizacao) */
        document.addEventListener('click', e => {
            const alvo = e.target.closest && e.target.closest('[data-nx-act]');
            const b = alvo && alvo.closest('.nx-taskblock');
            if (!alvo || !b) return;
            const act = alvo.dataset.nxAct;
            const row = alvo.closest('.nx-tb-row');
            const id = row && row.dataset.id;
            if (act === 'toggle' && id) toggleTaskCompletion(id);
            else if (act === 'add') _adicionarDoQuadro(b);
            else if (act === 'view' && id) openTaskPeek(id);
            else if (act === 'del' && id) {
                if (!confirm('Excluir esta tarefa? Ela também sai da aba Tarefas.')) return;
                state.tasks = state.tasks.filter(t => t.id !== id);
                selectedTaskIds.delete(id);
                if (selectedTaskId === id) closeTaskDetailDrawer();
                saveState(true, true); renderAll();
            } else if (act === 'edit' && id) _editarNoQuadro(b, row, id);
            else if (act === 'unlink' && id) {
                const t = state.tasks.find(x => x.id === id);
                if (t) { delete t.noteId; saveState(true, true); renderAll(); showToast('Tarefa removida da página (continua na aba Tarefas).'); }
            }
            else if (act === 'proj' && id) _trocarProjeto(row, id);
            else if (act === 'up' || act === 'down') _moverQuadro(b, act);
            else if (act === 'search') {
                const painel = b.querySelector('.nx-tb-search');
                const abrir = painel.style.display === 'none';
                painel.style.display = abrir ? 'block' : 'none';
                if (abrir) { _resultadosBusca(b); const si = b.querySelector('.nx-tb-search-input'); if (si) si.focus(); }
            }
            else if (act === 'link') {
                const t = state.tasks.find(x => x.id === alvo.dataset.id);
                if (t && (Number(t.progress) || 0) >= 100) { showToast('Tarefa já concluída não pode ser vinculada.'); return; }
                if (t) { t.noteId = b.dataset.note; saveState(true, true); renderAll(); showToast('Tarefa vinculada a esta página.'); }
            }
        });

        function _trocarProjeto(row, id) {
            const t = state.tasks.find(x => x.id === id);
            const chip = row.querySelector('.nx-tb-proj');
            if (!t || !chip) return;
            const sel = document.createElement('select');
            sel.className = 'nx-tb-rowproj';
            sel.innerHTML = '<option value="">Sem projeto</option>' + state.projects.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join('');
            sel.value = t.projectId || '';
            chip.replaceWith(sel); sel.focus();
            let feito = false;
            const fim = salvar => {
                if (feito) return; feito = true;
                if (salvar) { t.projectId = sel.value || null; saveState(true, true); }
                sel.remove(); renderAll();
            };
            sel.addEventListener('change', () => fim(true));
            sel.addEventListener('blur', () => fim(false));
            sel.addEventListener('keydown', ev => { ev.stopPropagation(); if (ev.key === 'Escape') fim(false); });
        }

        /* Busca opcional nas tarefas ja existentes (sem acento / sem caixa) */
        function _norm(x) { return String(x || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase(); }
        function _resultadosBusca(b) {
            const q = _norm((b.querySelector('.nx-tb-search-input') || {}).value);
            const alvo = b.querySelector('.nx-tb-results');
            if (!alvo) return;
            const lista = state.tasks
                .filter(t => t.noteId !== b.dataset.note && (Number(t.progress) || 0) < 100 && (!q || _norm(t.title).includes(q)))
                .slice(0, 8);
            alvo.innerHTML = lista.length ? lista.map(t => {
                const pj = t.projectId && state.projects.find(p => p.id === t.projectId);
                const outra = t.noteId && state.notepad.find(n => n.id === t.noteId);
                return `<div class="nx-tb-res" data-nx-act="link" data-id="${escapeHtml(t.id)}" title="Vincular a esta página">
                    <i class="fa-solid fa-link"></i><span class="nx-tb-title">${escapeHtml(t.title || '')}</span>
                    ${pj ? `<span class="nx-tb-proj">${escapeHtml(pj.name)}</span>` : ''}
                    ${outra ? `<span class="nx-tb-proj vazio" style="opacity:1" title="Hoje está na página: ${escapeHtml(outra.title || '')}">em outra página</span>` : ''}
                </div>`;
            }).join('') : '<div class="nx-tb-empty">Nenhuma tarefa em andamento encontrada.</div>';
        }
        document.addEventListener('input', e => {
            if (e.target.classList && e.target.classList.contains('nx-tb-search-input')) _resultadosBusca(e.target.closest('.nx-taskblock'));
        });

        /* Mover o quadro pela pagina: setas (um bloco por clique) ou arrastando o puxador */
        function _salvarPosicao(ed) { onPaneInput(Number(ed.dataset.pane)); }
        function _moverQuadro(b, dir) {
            const ed = b.closest('.note-editor'); if (!ed) return;
            if (dir === 'up' && b.previousElementSibling) ed.insertBefore(b, b.previousElementSibling);
            else if (dir === 'down' && b.nextElementSibling) ed.insertBefore(b.nextElementSibling, b);
            else return;
            if (b.scrollIntoView) b.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
            _salvarPosicao(ed);
        }
        document.addEventListener('mousedown', e => {
            const g = e.target.closest && e.target.closest('.nx-tb-grip');
            if (!g) return;
            const b = g.closest('.nx-taskblock'), ed = b && b.closest('.note-editor');
            if (!b || !ed) return;
            e.preventDefault();
            b.classList.add('nx-dragging');
            const linha = document.createElement('div'); linha.className = 'nx-drop-line'; document.body.appendChild(linha);
            let ref = null, antes = true;
            const mover = ev => {
                const er = ed.getBoundingClientRect();
                const filhos = Array.from(ed.children).filter(k => k !== b);
                ref = null; antes = true;
                for (const k of filhos) {
                    const r = k.getBoundingClientRect();
                    if (ev.clientY < r.top + r.height / 2) { ref = k; antes = true; break; }
                    ref = k; antes = false;
                }
                const r = ref ? ref.getBoundingClientRect() : er;
                linha.style.cssText = `display:block;left:${er.left + 16}px;width:${er.width - 32}px;top:${(antes ? r.top : r.bottom) - 1}px`;
                if (ev.clientY < er.top + 30) ed.scrollTop -= 14;
                else if (ev.clientY > er.bottom - 30) ed.scrollTop += 14;
            };
            const soltar = () => {
                document.removeEventListener('mousemove', mover);
                document.removeEventListener('mouseup', soltar);
                linha.remove(); b.classList.remove('nx-dragging');
                if (!ref) return;
                if (antes) ed.insertBefore(b, ref); else ed.insertBefore(b, ref.nextSibling);
                _salvarPosicao(ed);
            };
            document.addEventListener('mousemove', mover);
            document.addEventListener('mouseup', soltar);
        });

        function _adicionarDoQuadro(b) {
            const inp = b.querySelector('.nx-tb-input');
            if (!inp || !inp.value.trim()) return;
            const ps = b.querySelector('.nx-tb-projsel');
            const t = criarTarefaDaNota(b.dataset.note, inp.value, '', ps ? ps.value : '');
            if (t) { inp.value = ''; inp.focus(); }
        }

        function _editarNoQuadro(b, row, id) {
            const t = state.tasks.find(x => x.id === id);
            const alvo = row.querySelector('.nx-tb-title');
            if (!t || !alvo || row.querySelector('.nx-tb-edit')) return;
            const inp = document.createElement('input');
            inp.type = 'text'; inp.className = 'nx-tb-edit'; inp.value = t.title || ''; inp.maxLength = 300;
            alvo.replaceWith(inp); inp.focus(); inp.select();
            let feito = false;
            const fim = salvar => {
                if (feito) return; feito = true;
                const v = inp.value.trim();
                if (salvar && v) { t.title = v; saveState(true, true); }
                inp.remove();
                renderAll();
            };
            inp.addEventListener('keydown', ev => {
                ev.stopPropagation();
                if (ev.key === 'Enter') { ev.preventDefault(); fim(true); }
                else if (ev.key === 'Escape') { ev.preventDefault(); fim(false); }
            });
            inp.addEventListener('blur', () => fim(true));
        }

        // Enter no campo de nova tarefa; teclas dentro do quadro nao vazam para o editor/atalhos
        document.addEventListener('keydown', e => {
            if (!(e.target.classList && (e.target.classList.contains('nx-tb-input') || e.target.classList.contains('nx-tb-search-input') || e.target.classList.contains('nx-tb-projsel')))) return;
            if (!e.target.classList.contains('nx-tb-input')) { e.stopPropagation(); return; }
            e.stopPropagation();
            if (e.key === 'Enter') { e.preventDefault(); _adicionarDoQuadro(e.target.closest('.nx-taskblock')); }
        }, true);

        /* Botao flutuante ao selecionar texto */
        (function () {
            const fab = document.createElement('div');
            fab.id = 'nx-sel-fab';
            fab.innerHTML = '<span data-fab="task"><i class="fa-regular fa-square-check" style="margin-right:6px"></i>Criar tarefa</span><span class="fab-sep"></span><span data-fab="code"><i class="fa-solid fa-code" style="margin-right:6px"></i>Código</span>';
            fab.addEventListener('mousedown', e => e.preventDefault());      // mantem a selecao
            fab.addEventListener('click', e => {
                const a = e.target.closest('[data-fab]');
                if (!a) return;
                if (a.dataset.fab === 'code') codeFromSelection(); else taskFromSelection();
            });
            document.body.appendChild(fab);
            let raf = 0;
            document.addEventListener('selectionchange', () => {
                cancelAnimationFrame(raf);
                raf = requestAnimationFrame(() => {
                    const r = _textoSelecionadoNoEditor();
                    if (!r) { fab.style.display = 'none'; return; }
                    const rg = window.getSelection().getRangeAt(0);
                    const rect = rg.getBoundingClientRect ? rg.getBoundingClientRect() : null;
                    if (!rect || (!rect.width && !rect.height)) { fab.style.display = 'none'; return; }
                    fab.style.display = 'block';
                    const w = fab.offsetWidth;
                    fab.style.left = Math.max(8, Math.min(window.innerWidth - w - 8, rect.left + rect.width / 2 - w / 2)) + 'px';
                    fab.style.top = (rect.top > 44 ? rect.top - 36 : rect.bottom + 8) + 'px';
                });
            });
        })();

        /* =====================================================================
           BARRA DE APLICATIVOS + PAINEL LATERAL DIREITO
           ===================================================================== */
        const NX_PAINEIS = {
            formatacao: 'Formatação', anexos: 'Anexos e links', tarefas: 'Tarefas da página',
            mencoes: 'Menções e backlinks', captura: 'Captura rápida', recorrentes: 'Tarefas recorrentes', modelos: 'Modelos'
        };
        const NX_DA_VAULT = ['formatacao', 'anexos', 'tarefas', 'mencoes'];
        let nxPainel = null;

        function nxAbrirPainel(id, forcar) {
            if (!NX_PAINEIS[id]) return;
            if (nxPainel === id && !forcar) { nxFecharPainel(); return; }
            if (NX_DA_VAULT.includes(id) && appMode !== 'notepad') switchAppMode('notepad');
            nxPainel = id;
            const pop = document.getElementById('nx-sidepanel');
            pop.classList.remove('hidden');
            pop.style.animation = 'none'; void pop.offsetWidth; pop.style.animation = '';
            const topo = 56;   // logo abaixo do cabecalho, como o aviso de atualizacao; cresce para baixo
            pop.style.top = topo + 'px';
            pop.style.maxHeight = (window.innerHeight - topo - 16) + 'px';
            document.getElementById('nx-sp-title').textContent = NX_PAINEIS[id];
            document.querySelectorAll('#nx-sidepanel .nx-sec').forEach(sec => sec.classList.toggle('on', sec.dataset.p === id));
            nxRailSync();
            nxRenderPainel();
            if (id === 'captura') setTimeout(() => { const i = document.getElementById('nx-cap-input'); if (i) i.focus(); }, 30);
        }
        function nxFecharPainel() {
            nxPainel = null;
            document.getElementById('nx-sidepanel').classList.add('hidden');
            nxRailSync();
        }
        function nxRailSync() {
            const naVault = appMode === 'notepad';
            const g = document.getElementById('nx-rail-vault');
            if (g) g.classList.toggle('hidden', !naVault);
            if (!naVault && NX_DA_VAULT.includes(nxPainel)) { nxFecharPainel(); return; }
            document.querySelectorAll('#nx-apprail button[data-b]').forEach(b => b.classList.toggle('on', b.dataset.b === nxPainel));
            const n = ntResNota();
            const qt = n ? state.tasks.filter(t => t.noteId === n.id && (Number(t.progress) || 0) < 100).length : 0;
            const bt = document.getElementById('nx-rb-tarefas'); if (bt) bt.textContent = qt || '';
            const bm = document.getElementById('nx-rb-mencoes'); if (bm) bm.textContent = n ? (nxCitacoesDe(n.id).length || '') : '';
            const br = document.getElementById('nt-res-count'); if (br && !(Number(br.textContent) > 0)) br.textContent = '';
        }
        function nxRenderPainel() {
            if (nxPainel === 'anexos') ntResRender();
            else if (nxPainel === 'tarefas') nxRenderTarefasPagina();
            else if (nxPainel === 'mencoes') nxRenderMencoes();
            else if (nxPainel === 'recorrentes') nxRenderRecorrentes();
            else if (nxPainel === 'modelos') nxRenderModelos();
            else if (nxPainel === 'captura') { nxCapturaPreview(); nxCapturaStatus(); }
        }
        function nxPainelAtualizar() {
            try { nxRailSync(); if (nxPainel && nxPainel !== 'captura') nxRenderPainel(); } catch (e) { console.warn(e); }
        }

        // Os anexos agora vivem no painel lateral: abrir = abrir o painel.
        ntResAberto = true;
        ntResAbrirPainel = function () { ntResAberto = true; nxAbrirPainel('anexos', true); };
        ntResToggle = function () {
            if (!ntResNota()) { showToast('Abra uma nota do Vault primeiro.'); return; }
            nxAbrirPainel('anexos');
        };

        // Mantem o painel em dia com o resto do app sem mexer em cada funcao.
        (function () {
            const _ra = renderAll; renderAll = function () { const r = _ra.apply(this, arguments); nxPainelAtualizar(); return r; };
            const _rh = refreshNoteHeader; refreshNoteHeader = function () { const r = _rh.apply(this, arguments); nxPainelAtualizar(); return r; };
            const _sm = switchAppMode; switchAppMode = function () { const r = _sm.apply(this, arguments); nxPainelAtualizar(); return r; };
        })();

        function nxItem(icone, titulo, sub, attrs, extraCls) {
            return `<div class="nx-item ${extraCls || ''}" ${attrs || ''}><i class="${icone}"></i><span class="t">${escapeHtml(titulo)}${sub ? `<span class="s">${sub}</span>` : ''}</span></div>`;
        }

        function nxRenderTarefasPagina() {
            const box = document.getElementById('nx-pg-tarefas'); if (!box) return;
            const n = ntResNota();
            if (!n) { box.innerHTML = '<div class="nx-empty">Abra uma página do Vault.</div>'; return; }
            const lista = state.tasks.filter(t => t.noteId === n.id)
                .sort((a, b) => ((Number(a.progress) || 0) >= 100) - ((Number(b.progress) || 0) >= 100));
            box.innerHTML = lista.length ? lista.map(t => {
                const feita = (Number(t.progress) || 0) >= 100;
                const sub = [t.dueDate ? formatDateBR(t.dueDate) : '', t.priority || '', t.recurrence ? textoRecorrencia(t.recurrence) : ''].filter(Boolean).join(' · ');
                return nxItem(feita ? 'fa-solid fa-circle-check' : 'fa-regular fa-circle', t.title || '', escapeHtml(sub),
                    `onclick="openTaskPeek('${escapeJsStr(t.id)}')"`, feita ? 'done' : '');
            }).join('') : '<div class="nx-empty">Nenhuma tarefa nesta página. Use "Quadro" ou selecione um texto e clique em "Da seleção".</div>';
        }

        /* ---------------- Mencoes e backlinks ---------------- */
        function nxCitacoesDe(noteId) {
            const alvo = '#nx-note:' + noteId;
            return state.notepad.filter(n => n.id !== noteId && String(n.content || '').includes(alvo));
        }
        function nxCitadosPor(nota) {
            const html = String((nota && nota.content) || '');
            const notas = [], tarefas = [];
            html.replace(/#nx-(note|task):([A-Za-z0-9_\-]+)/g, (m, tipo, id) => {
                const lista = tipo === 'note' ? notas : tarefas;
                if (!lista.includes(id)) lista.push(id);
                return m;
            });
            return {
                notas: notas.map(id => state.notepad.find(n => n.id === id)).filter(Boolean),
                tarefas: tarefas.map(id => state.tasks.find(t => t.id === id)).filter(Boolean)
            };
        }
        function nxAbrirPaginaCitada(id) {
            if (!state.notepad.some(n => n.id === id)) { showToast('Esta página não existe mais.'); return; }
            abrirNotaDaTarefa(id);
        }
        function nxRenderMencoes() {
            const ent = document.getElementById('nx-men-entrada'), sai = document.getElementById('nx-men-saida');
            if (!ent || !sai) return;
            const n = ntResNota();
            if (!n) { ent.innerHTML = sai.innerHTML = '<div class="nx-empty">Abra uma página do Vault.</div>'; return; }
            const de = nxCitacoesDe(n.id);
            ent.innerHTML = de.length ? de.map(x => nxItem('fa-regular fa-file-lines', x.title || 'Sem título', '',
                `onclick="nxAbrirPaginaCitada('${escapeJsStr(x.id)}')"`)).join('') : '<div class="nx-empty">Nenhuma página cita esta ainda.</div>';
            const c = nxCitadosPor(n);
            const itens = c.notas.map(x => nxItem('fa-regular fa-file-lines', x.title || 'Sem título', '', `onclick="nxAbrirPaginaCitada('${escapeJsStr(x.id)}')"`))
                .concat(c.tarefas.map(t => nxItem((Number(t.progress) || 0) >= 100 ? 'fa-solid fa-circle-check' : 'fa-regular fa-square-check', t.title || '',
                    t.dueDate ? 'Prazo ' + formatDateBR(t.dueDate) : '', `onclick="openTaskPeek('${escapeJsStr(t.id)}')"`)));
            sai.innerHTML = itens.length ? itens.join('') : '<div class="nx-empty">Esta página ainda não cita nada.</div>';
        }

        /* Autocompletar: [[ lista paginas, @ lista tarefas */
        let nxMen = null;
        const nxMenBox = (() => { const d = document.createElement('div'); d.id = 'nx-men'; document.body.appendChild(d); return d; })();
        nxMenBox.addEventListener('mousedown', e => {
            e.preventDefault();
            const o = e.target.closest('.o'); if (!o || !nxMen) return;
            nxMen.idx = Number(o.dataset.i); nxMenEscolher();
        });
        function nxMenFechar() { nxMen = null; nxMenBox.style.display = 'none'; }
        function nxMenDetectar(ed) {
            const sel = window.getSelection();
            if (!sel || !sel.rangeCount || !sel.isCollapsed) return nxMenFechar();
            const tn = sel.anchorNode;
            if (!tn || tn.nodeType !== 3 || !ed.contains(tn) || (tn.parentElement && tn.parentElement.closest('a, pre, code, .nx-taskblock'))) return nxMenFechar();
            const antes = tn.nodeValue.slice(0, sel.anchorOffset);
            let tipo = null, q = '', ini = 0, m;
            if ((m = antes.match(/\[\[([^\[\]\n]{0,40})$/))) { tipo = 'note'; q = m[1]; ini = antes.length - m[0].length; }
            else if ((m = antes.match(/(^|[\s\u00a0])@([^\s\u00a0@]{0,30})$/))) { tipo = 'task'; q = m[2]; ini = antes.length - m[2].length - 1; }
            if (!tipo) return nxMenFechar();
            const nq = _norm(q);
            const atual = _notaDoEditor(ed);
            let itens;
            if (tipo === 'note') {
                itens = state.notepad.filter(n => n.id !== atual && (!nq || _norm(n.title).includes(nq)))
                    .slice(0, 8).map(n => ({ id: n.id, titulo: n.title || 'Sem título', icone: n.icon || 'fa-regular fa-file-lines' }));
                if (q.trim() && !state.notepad.some(n => _norm(n.title) === nq)) itens.push({ novo: true, titulo: q.trim(), icone: 'fa-solid fa-plus' });
            } else {
                itens = state.tasks.filter(t => !nq || _norm(t.title).includes(nq))
                    .sort((a, b) => ((Number(a.progress) || 0) >= 100) - ((Number(b.progress) || 0) >= 100))
                    .slice(0, 8).map(t => ({ id: t.id, titulo: t.title || '', icone: (Number(t.progress) || 0) >= 100 ? 'fa-solid fa-circle-check' : 'fa-regular fa-square-check' }));
            }
            if (!itens.length) return nxMenFechar();
            nxMen = { ed, tipo, tn, ini, fim: sel.anchorOffset, itens, idx: nxMen && nxMen.tipo === tipo ? Math.min(nxMen.idx, itens.length - 1) : 0 };
            nxMenPintar();
            const rg = sel.getRangeAt(0).cloneRange();
            let rect = rg.getBoundingClientRect();
            if (!rect || (!rect.width && !rect.height && !rect.top)) rect = tn.parentElement.getBoundingClientRect();
            nxMenBox.style.display = 'block';
            const h = nxMenBox.offsetHeight;
            nxMenBox.style.left = Math.max(8, Math.min(window.innerWidth - 310, rect.left)) + 'px';
            nxMenBox.style.top = (rect.bottom + h + 12 < window.innerHeight ? rect.bottom + 6 : rect.top - h - 6) + 'px';
        }
        function nxMenPintar() {
            const titulo = nxMen.tipo === 'note' ? 'Citar página' : 'Citar tarefa';
            nxMenBox.innerHTML = `<div class="h">${titulo}</div>` + nxMen.itens.map((it, i) =>
                `<div class="o ${i === nxMen.idx ? 'sel' : ''}" data-i="${i}"><i class="${escapeHtml(it.icone)}"></i><span class="t">${it.novo ? 'Criar página “' + escapeHtml(it.titulo) + '”' : escapeHtml(it.titulo)}</span></div>`).join('');
        }
        function nxMenEscolher() {
            if (!nxMen) return;
            const it = nxMen.itens[nxMen.idx]; if (!it) return;
            const { ed, tn, ini, fim, tipo } = nxMen;
            nxMenFechar();
            let id = it.id, titulo = it.titulo;
            if (it.novo) {
                const pai = _notaDoEditor(ed);
                const nova = { id: 'note-' + Date.now(), parentId: pai || null, title: titulo, icon: 'fa-regular fa-file-lines', content: '<p></p>', expanded: true, createdAt: new Date().toISOString() };
                state.notepad.push(nova);
                id = nova.id;
                renderNotepadTree();
            }
            const sel = window.getSelection();
            const r = document.createRange();
            try { r.setStart(tn, ini); r.setEnd(tn, Math.min(fim, tn.nodeValue.length)); } catch (e) { return; }
            sel.removeAllRanges(); sel.addRange(r);
            const href = (tipo === 'note' ? '#nx-note:' : '#nx-task:') + id;
            document.execCommand('insertHTML', false, `<a href="${escapeHtml(href)}">${tipo === 'task' ? '@' : ''}${escapeHtml(titulo)}</a>&nbsp;`);
            onPaneInput(Number(ed.dataset.pane));
            setTimeout(nxPainelAtualizar, 900);
        }
        document.addEventListener('input', e => {
            const ed = e.target && e.target.closest && e.target.closest('.note-editor');
            if (ed) nxMenDetectar(ed); else nxMenFechar();
        });
        document.addEventListener('keydown', e => {
            if (!nxMen) return;
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault(); e.stopPropagation();
                const n = nxMen.itens.length;
                nxMen.idx = (nxMen.idx + (e.key === 'ArrowDown' ? 1 : n - 1)) % n;
                nxMenPintar();
            } else if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); e.stopPropagation(); nxMenEscolher(); }
            else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); nxMenFechar(); }
        }, true);
        document.addEventListener('mousedown', e => { if (nxMen && !nxMenBox.contains(e.target)) nxMenFechar(); });

        /* ---------------- Datas e recorrencia ---------------- */
        function _isoLocal(d) { return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0'); }
        function _dataIso(iso) { const p = String(iso || '').split('-').map(Number); return p.length === 3 && p[0] ? new Date(p[0], p[1] - 1, p[2]) : null; }
        function _hoje0() { const d = new Date(); d.setHours(0, 0, 0, 0); return d; }
        function textoRecorrencia(r) {
            if (!r || !r.freq) return '';
            const n = Math.max(1, parseInt(r.interval, 10) || 1);
            if (r.freq === 'weekday') return 'Dias úteis';
            const nomes = { day: ['Todo dia', 'dias'], week: ['Toda semana', 'semanas'], month: ['Todo mês', 'meses'], year: ['Todo ano', 'anos'] }[r.freq];
            if (!nomes) return '';
            if (r.freq === 'week' && n === 2) return 'A cada 2 semanas (quinzenal)';
            return n === 1 ? nomes[0] : `A cada ${n} ${nomes[1]}`;
        }
        function _passoRecorrencia(d, r) {
            const n = Math.max(1, parseInt(r.interval, 10) || 1);
            const x = new Date(d);
            if (r.freq === 'day') x.setDate(x.getDate() + n);
            else if (r.freq === 'weekday') { do { x.setDate(x.getDate() + 1); } while (x.getDay() === 0 || x.getDay() === 6); }
            else if (r.freq === 'week') x.setDate(x.getDate() + 7 * n);
            else if (r.freq === 'month') {
                const dia = d.getDate(); x.setDate(1); x.setMonth(x.getMonth() + n);
                x.setDate(Math.min(dia, new Date(x.getFullYear(), x.getMonth() + 1, 0).getDate()));
            } else if (r.freq === 'year') x.setFullYear(x.getFullYear() + n);
            else x.setDate(x.getDate() + 1);
            return x;
        }
        function proximaOcorrencia(iso, r) {
            const hoje = _hoje0();
            let d = _passoRecorrencia(_dataIso(iso) || hoje, r);
            for (let i = 0; d < hoje && i < 500; i++) d = _passoRecorrencia(d, r);   // concluida atrasada: pula ate hoje
            return _isoLocal(d);
        }
        /* Chamado em todo saveState: qualquer caminho que conclua a tarefa (lista,
           kanban, quadro da pagina, lote, slider) gera a proxima ocorrencia. */
        function processarRecorrencias() {
            let criou = false;
            const hojeIso = _isoLocal(new Date());
            const serieDe = x => x.recurSerie || x.id;
            for (const t of state.tasks.slice()) {
                if (!t || !t.recurrence || !t.recurrence.freq || t.recurNext || (Number(t.progress) || 0) < 100) continue;
                // Ja existe uma ocorrencia aberta desta serie (ou, em dados antigos sem serie, uma aberta
                // com o mesmo titulo e a mesma regra)? Liga nela em vez de criar outra copia.
                const aberta = state.tasks.find(o => o !== t && o.recurrence && (Number(o.progress) || 0) < 100 &&
                    (serieDe(o) === serieDe(t) || o.recurSerie === t.id ||
                     (!o.recurSerie && !t.recurSerie && o.title === t.title && o.recurrence.freq === t.recurrence.freq)));
                if (aberta) { t.recurNext = aberta.id; continue; }
                const nova = JSON.parse(JSON.stringify(t));
                nova.recurSerie = serieDe(t);
                nova.id = 'task-' + Date.now() + '-' + Math.floor(Math.random() * 100000);
                nova.progress = 0;
                nova.steps = (nova.steps || []).map((st, i) => ({ ...st, id: 'step-' + Date.now() + '-' + i, completed: false }));
                nova.dueDate = proximaOcorrencia(t.dueDate, t.recurrence);
                nova.createdAt = new Date().toISOString();
                nova.isMyDay = nova.dueDate === hojeIso;
                delete nova.recurNext;
                t.recurNext = nova.id;
                const idx = state.tasks.indexOf(t);
                state.tasks.splice(idx < 0 ? 0 : idx, 0, nova);
                criou = true;
                if (selectedTaskId === t.id) {
                    selectedTaskId = nova.id;
                    try { populateDrawer(nova); } catch (e) { }
                }
                showToast(`Tarefa recorrente: próxima em ${formatDateBR(nova.dueDate)}`);
            }
            return criou;
        }
        function nxSyncRecDrawer(t) {
            const f = document.getElementById('detailTaskRecFreq'), i = document.getElementById('detailTaskRecInt'), b = document.getElementById('detailTaskRecIntBox');
            if (!f) return;
            const r = t && t.recurrence;
            f.value = (r && r.freq) || '';
            if (i) i.value = (r && r.interval) || 1;
            if (b) b.classList.toggle('hidden', !r || r.freq === 'weekday');
        }
        function nxRenderRecorrentes() {
            const box = document.getElementById('nx-rec-lista'); if (!box) return;
            const lista = state.tasks.filter(t => t.recurrence && t.recurrence.freq && (Number(t.progress) || 0) < 100)
                .sort((a, b) => String(a.dueDate || '9').localeCompare(String(b.dueDate || '9')));
            box.innerHTML = lista.length ? lista.map(t => {
                const pj = t.projectId && state.projects.find(p => p.id === t.projectId);
                const sub = [textoRecorrencia(t.recurrence), t.dueDate ? 'próxima ' + formatDateBR(t.dueDate) : '', pj ? pj.name : ''].filter(Boolean).join(' · ');
                return nxItem('fa-solid fa-rotate', t.title || '', escapeHtml(sub), `onclick="openTaskFromNotif('${escapeJsStr(t.id)}')"`);
            }).join('') : '<div class="nx-empty">Nenhuma tarefa recorrente ainda.</div>';
        }

        /* ---------------- Captura rapida (texto natural) ---------------- */
        const NX_DIAS = { domingo: 0, segunda: 1, terca: 2, quarta: 3, quinta: 4, sexta: 5, sabado: 6 };
        function _proxDiaSemana(dow) { const d = _hoje0(); while (d.getDay() !== dow) d.setDate(d.getDate() + 1); return d; }
        function nxParseCapture(bruto) {
            let txt = ' ' + String(bruto || '').replace(/\s+/g, ' ').trim() + ' ';
            const r = { title: '', dueDate: '', projectId: null, priority: null, recurrence: null };
            const hoje = _hoje0();
            const mais = n => { const d = new Date(hoje); d.setDate(d.getDate() + n); return d; };
            const W = w => new RegExp('(?<=\\s)(?:' + w + ')(?=[\\s,.;!?])', 'i');
            const tirar = (re, fn) => { const m = txt.match(re); if (m && fn(m) !== false) txt = txt.replace(m[0], ' '); return !!m; };
            const DIA = '(segunda|ter[çc]a|quarta|quinta|sexta|s[áa]bado|domingo)(?:-feira)?';
            const diaN = s => NX_DIAS[_norm(s).replace('-feira', '')];

            // #projeto (so remove do titulo se achar o projeto)
            txt = txt.replace(/(?<=\s)#([^\s#!]+)/g, (m0, nome) => {
                const q = _norm(nome).replace(/[\s\-_]/g, '');
                const p = state.projects.find(p => _norm(p.name).replace(/[\s\-_]/g, '') === q)
                    || state.projects.find(p => _norm(p.name).replace(/[\s\-_]/g, '').includes(q));
                if (!p) return m0;
                r.projectId = p.id; return ' ';
            });
            tirar(W('!(urgente|alta|m[ée]dia|baixa)'), m => { r.priority = { urgente: 'Urgente', alta: 'Alta', media: 'Média', baixa: 'Baixa' }[_norm(m[1])]; });

            // Recorrencia
            tirar(W('todos os dias|todo dia|diariamente'), () => { r.recurrence = { freq: 'day', interval: 1 }; });
            tirar(W('dias [úu]teis'), () => { r.recurrence = { freq: 'weekday', interval: 1 }; });
            tirar(W('(?:toda|todo|todas as|todos os) ' + DIA + 's?'), m => { r.recurrence = { freq: 'week', interval: 1 }; r.dueDate = _isoLocal(_proxDiaSemana(diaN(m[1]))); });
            tirar(W('toda semana|semanalmente'), () => { r.recurrence = { freq: 'week', interval: 1 }; });
            tirar(W('quinzenalmente|a cada quinze dias'), () => { r.recurrence = { freq: 'week', interval: 2 }; });
            tirar(W('todo m[êe]s|mensalmente'), () => { r.recurrence = { freq: 'month', interval: 1 }; });
            tirar(W('todo ano|anualmente'), () => { r.recurrence = { freq: 'year', interval: 1 }; });
            tirar(W('a cada (\\d{1,2}) (dias?|semanas?|m[êe]s|meses|anos?)'), m => {
                const u = _norm(m[2]); r.recurrence = { freq: u.startsWith('dia') ? 'day' : u.startsWith('sem') ? 'week' : u.startsWith('m') ? 'month' : 'year', interval: Number(m[1]) };
            });

            // Datas
            if (!r.dueDate) {
                tirar(W('depois de amanh[ãa]'), () => { r.dueDate = _isoLocal(mais(2)); })
                || tirar(W('amanh[ãa]'), () => { r.dueDate = _isoLocal(mais(1)); })
                || tirar(W('hoje'), () => { r.dueDate = _isoLocal(hoje); })
                || tirar(W('pr[óo]xima semana|semana que vem'), () => { r.dueDate = _isoLocal(mais(7)); })
                || tirar(W('em (\\d{1,3}) dias?'), m => { r.dueDate = _isoLocal(mais(Number(m[1]))); })
                || tirar(W('(\\d{1,2})/(\\d{1,2})(?:/(\\d{2,4}))?'), m => {
                    const dd = Number(m[1]), mm = Number(m[2]); let aa = m[3] ? Number(m[3]) : hoje.getFullYear();
                    if (aa < 100) aa += 2000;
                    if (mm < 1 || mm > 12 || dd < 1 || dd > 31) return false;
                    let d = new Date(aa, mm - 1, dd);
                    if (!m[3] && d < hoje) d = new Date(aa + 1, mm - 1, dd);
                    r.dueDate = _isoLocal(d);
                })
                || tirar(W('(?:na |no |nesta |nessa |pr[óo]xima |pr[óo]ximo |at[ée] )' + DIA), m => { r.dueDate = _isoLocal(_proxDiaSemana(diaN(m[1]))); })
                || tirar(new RegExp('(?<=\\s)' + DIA + '(?=\\s*$)', 'i'), m => { r.dueDate = _isoLocal(_proxDiaSemana(diaN(m[1]))); });   // "sexta" no fim do texto
            }
            if (r.recurrence && !r.dueDate) r.dueDate = _isoLocal(hoje);
            r.title = txt.replace(/\s+/g, ' ').trim().replace(/^[-–,;:]+\s*/, '');
            return r;
        }
        function nxCriarDaCaptura(texto) {
            const r = nxParseCapture(texto);
            if (!r.title) return null;
            const hojeIso = _isoLocal(new Date());
            const t = {
                id: 'task-' + Date.now() + '-' + Math.floor(Math.random() * 1000),
                title: r.title.slice(0, 300), notes: '',
                categoryId: (state.categories[0] && state.categories[0].id) || null,
                projectId: r.projectId, priority: r.priority || 'Média', progress: 0,
                isStarred: false, isMyDay: r.dueDate === hojeIso, dueDate: r.dueDate,
                steps: [], links: [], attachments: [], createdAt: new Date().toISOString()
            };
            if (r.recurrence) t.recurrence = r.recurrence;
            state.tasks.unshift(t);
            saveState(true, true);
            renderAll();
            return t;
        }
        function nxResumoTarefa(t) {
            const pj = t.projectId && state.projects.find(p => p.id === t.projectId);
            return [t.dueDate ? formatDateBR(t.dueDate) : '', pj ? pj.name : '', t.priority !== 'Média' ? t.priority : '', t.recurrence ? textoRecorrencia(t.recurrence) : ''].filter(Boolean).join(' · ');
        }
        // Chamado pela janelinha do Ctrl+Alt+N (via Python). Devolve o texto de confirmacao.
        window.nxQuickAdd = function (texto) {
            if (typeof isLoadedFromDisk !== 'undefined' && !isLoadedFromDisk) return '';
            const t = nxCriarDaCaptura(texto);
            if (!t) return '';
            const res = nxResumoTarefa(t);
            showToast('Tarefa criada pela captura rápida: ' + t.title);
            return 'Criada: ' + t.title + (res ? ' — ' + res : '');
        };
        function nxCapturaPreview() {
            const i = document.getElementById('nx-cap-input'), box = document.getElementById('nx-cap-prev');
            if (!i || !box) return;
            if (!i.value.trim()) { box.innerHTML = ''; return; }
            const r = nxParseCapture(i.value);
            const pj = r.projectId && state.projects.find(p => p.id === r.projectId);
            const chips = [r.title ? '“' + r.title + '”' : '', r.dueDate ? '📅 ' + formatDateBR(r.dueDate) : '', pj ? '📁 ' + pj.name : '',
                r.priority ? '🚩 ' + r.priority : '', r.recurrence ? '🔁 ' + textoRecorrencia(r.recurrence) : ''].filter(Boolean);
            box.innerHTML = chips.map(c => `<span class="nx-chip">${escapeHtml(c)}</span>`).join('');
        }
        function nxCapturaCriar() {
            const i = document.getElementById('nx-cap-input'); if (!i) return;
            const t = nxCriarDaCaptura(i.value);
            if (!t) { showToast('Escreva o título da tarefa.'); return; }
            i.value = ''; nxCapturaPreview();
            const res = nxResumoTarefa(t);
            showToast('Tarefa criada' + (res ? ': ' + res : '.'));
        }
        async function nxCapturaStatus() {
            const el = document.getElementById('nx-cap-status'); if (!el) return;
            try {
                const st = await window.pywebview.api.quick_capture_status();
                el.innerHTML = st && st.status === 'ok'
                    ? '<b>Ctrl+Alt+N</b> abre a captura rápida de qualquer programa do Windows.'
                    : 'O atalho Ctrl+Alt+N não está disponível (outro programa pode estar usando).';
            } catch (e) { el.textContent = ''; }
        }
        document.addEventListener('input', e => { if (e.target && e.target.id === 'nx-cap-input') nxCapturaPreview(); });
        document.addEventListener('keydown', e => {
            if (e.target && e.target.id === 'nx-cap-input' && e.key === 'Enter') { e.preventDefault(); nxCapturaCriar(); }
        });

        /* ---------------- Modelos ---------------- */
        // O usuario monta o modelo do zero: tarefas com prazo relativo ao inicio, ou as secoes de uma pagina.
        let nxTplUsando = null;
        let nxTplRasc = null;   // rascunho do modelo que esta sendo criado/editado
        const NX_TPL_PRIOS = ['Baixa', 'Média', 'Alta', 'Urgente'];
        function nxTodosModelos() { return state.templates || []; }
        function nxTplTarefaVazia(offset) { return { title: '', offset: offset === undefined ? '' : offset, priority: 'Média', steps: '' }; }
        function nxSecoesDoHtml(html) {
            const d = document.createElement('div'); d.innerHTML = html || '';
            return Array.from(d.querySelectorAll('h1,h2,h3')).map(h => h.textContent.trim()).filter(Boolean).join('\n');
        }
        function nxTplNovo(kind) {
            nxTplRasc = { id: null, kind: kind || 'project', name: '', tasks: [nxTplTarefaVazia(0)], secoes: '', comData: true, comTarefas: false };
            nxRenderEditorModelo();
            nxTplFoco('#nx-tpl-r-nome');
        }
        function nxTplEditar(id) {
            const m = nxTodosModelos().find(x => x.id === id); if (!m) return;
            const legado = m.kind === 'note' && m.secoes === undefined;
            nxTplRasc = { id: m.id, kind: m.kind, name: m.name || '', icon: m.icon,
                tasks: (m.tasks || []).map(t => ({ title: t.title || '', offset: (t.offset === null || t.offset === undefined) ? '' : t.offset,
                    priority: t.priority || 'Média', steps: (t.steps || []).join('; '), notes: t.notes || '', categoryId: t.categoryId || null, recurrence: t.recurrence })),
                secoes: legado ? nxSecoesDoHtml(m.content) : (m.secoes || ''),
                comData: legado ? String(m.content || '').includes('{data}') : !!m.comData,
                comTarefas: legado ? String(m.content || '').includes('data-nx-tasks') : !!m.comTarefas };
            if (legado) nxTplRasc.legado = { content: m.content, secoes: nxTplRasc.secoes, comData: nxTplRasc.comData, comTarefas: nxTplRasc.comTarefas };
            if (nxTplRasc.kind === 'project' && !nxTplRasc.tasks.length) nxTplRasc.tasks.push(nxTplTarefaVazia(0));
            nxRenderEditorModelo();
            nxTplFoco('#nx-tpl-r-nome');
        }
        function nxTplFoco(sel) { setTimeout(() => { const i = document.querySelector(sel); if (i) i.focus(); }, 30); }
        function nxTplTipo(k) {
            if (!nxTplRasc) return;
            nxTplRasc.kind = k;
            if (k === 'project' && !nxTplRasc.tasks.length) nxTplRasc.tasks.push(nxTplTarefaVazia(0));
            nxRenderEditorModelo();
        }
        function nxTplAddTarefa() {
            const ts = nxTplRasc.tasks;
            const ult = ts.length ? parseInt(ts[ts.length - 1].offset, 10) : NaN;
            ts.push(nxTplTarefaVazia(isNaN(ult) ? '' : ult + 1));
            nxRenderEditorModelo();
            nxTplFoco('.nx-tpl-row:last-child .nx-tpl-tit');
        }
        function nxTplRemTarefa(i) {
            nxTplRasc.tasks.splice(i, 1);
            if (!nxTplRasc.tasks.length) nxTplRasc.tasks.push(nxTplTarefaVazia(0));
            nxRenderEditorModelo();
        }
        function nxTplCancelar() { nxTplRasc = null; nxRenderEditorModelo(); }
        function nxRenderEditorModelo() {
            const box = document.getElementById('nx-tpl-editor'), novo = document.getElementById('nx-tpl-novo');
            if (!box) return;
            if (!nxTplRasc) { box.innerHTML = ''; box.style.display = 'none'; if (novo) novo.style.display = ''; return; }
            if (novo) novo.style.display = 'none';
            box.style.display = '';
            const r = nxTplRasc, proj = r.kind === 'project';
            const tipo = `<div class="nx-seg"><button class="${proj ? 'on' : ''}" onclick="nxTplTipo('project')"><i class="fa-solid fa-folder-tree"></i> Projeto</button><button class="${proj ? '' : 'on'}" onclick="nxTplTipo('note')"><i class="fa-regular fa-file-lines"></i> Página</button></div>`;
            const nome = `<input class="nx-in" id="nx-tpl-r-nome" maxlength="80" value="${escapeHtml(r.name)}" placeholder="${proj ? 'Nome do modelo (ex: Mudança de casa)' : 'Nome do modelo (ex: Diário de leitura)'}" oninput="nxTplRasc.name=this.value">`;
            let corpo;
            if (proj) {
                corpo = `<div class="nx-lbl">Tarefas</div><div class="nx-tpl-rows">` + r.tasks.map((t, i) => `<div class="nx-tpl-row">
                        <input class="nx-in nx-tpl-tit" maxlength="200" value="${escapeHtml(t.title)}" placeholder="Tarefa ${i + 1}" oninput="nxTplRasc.tasks[${i}].title=this.value">
                        <div class="nx-tpl-meta">
                            <label title="Dias depois da data de início escolhida ao usar o modelo">Dia <input class="nx-in" type="number" min="0" max="3650" value="${escapeHtml(String(t.offset))}" placeholder="—" oninput="nxTplRasc.tasks[${i}].offset=this.value"></label>
                            <select class="nx-in" onchange="nxTplRasc.tasks[${i}].priority=this.value">${NX_TPL_PRIOS.map(pr => `<option value="${pr}" ${pr === t.priority ? 'selected' : ''}>${pr}</option>`).join('')}</select>
                            <button class="del" title="Remover tarefa" onclick="nxTplRemTarefa(${i})"><i class="fa-solid fa-xmark"></i></button>
                        </div>
                        <input class="nx-in nx-tpl-steps" maxlength="500" value="${escapeHtml(t.steps)}" placeholder="Etapas (opcional, separe por ;)" oninput="nxTplRasc.tasks[${i}].steps=this.value">
                    </div>`).join('') + `</div>
                    <button class="nx-wide" onclick="nxTplAddTarefa()"><i class="fa-solid fa-plus"></i> Adicionar tarefa</button>
                    <div class="nx-tip"><b>Dia</b> conta a partir da data de início que você escolhe ao usar o modelo (0 = no próprio dia). Em branco = sem prazo.</div>`;
            } else {
                corpo = `<div class="nx-lbl">Seções da página</div>
                    <textarea class="nx-in" id="nx-tpl-r-sec" rows="5" maxlength="2000" placeholder="Uma seção por linha&#10;ex: Livro&#10;Trechos marcantes&#10;O que aprendi" oninput="nxTplRasc.secoes=this.value">${escapeHtml(r.secoes)}</textarea>
                    <label class="nx-chk"><input type="checkbox" ${r.comData ? 'checked' : ''} onchange="nxTplRasc.comData=this.checked"> Data de criação no topo</label>
                    <label class="nx-chk"><input type="checkbox" ${r.comTarefas ? 'checked' : ''} onchange="nxTplRasc.comTarefas=this.checked"> Bloco de tarefas no fim</label>`;
            }
            box.innerHTML = `<div class="nx-lbl" style="margin-top:0">${r.id ? 'Editar modelo' : 'Novo modelo'}</div>` + tipo + nome + corpo
                + `<div class="nx-row2"><button class="nx-wide nx-primary" onclick="nxTplSalvar()">Salvar modelo</button><button class="nx-wide" onclick="nxTplCancelar()">Cancelar</button></div>`;
        }
        function nxTplSalvar() {
            const r = nxTplRasc; if (!r) return;
            const nome = String(r.name || '').trim().slice(0, 80);
            if (!nome) { showToast('Dê um nome ao modelo.'); nxTplFoco('#nx-tpl-r-nome'); return; }
            let m;
            if (r.kind === 'project') {
                const tarefas = r.tasks.map(t => {
                    const off = String(t.offset === undefined ? '' : t.offset).trim();
                    const n = parseInt(off, 10);
                    const x = { title: String(t.title || '').trim().slice(0, 200),
                        offset: (off === '' || isNaN(n)) ? null : Math.max(0, Math.min(3650, n)),
                        priority: NX_TPL_PRIOS.includes(t.priority) ? t.priority : 'Média',
                        steps: String(t.steps || '').split(';').map(z => z.trim()).filter(Boolean).slice(0, 50),
                        notes: t.notes || '', categoryId: t.categoryId || null };
                    if (t.recurrence) x.recurrence = t.recurrence;
                    return x;
                }).filter(t => t.title);
                if (!tarefas.length) { showToast('Adicione pelo menos uma tarefa.'); nxTplFoco('.nx-tpl-tit'); return; }
                m = { kind: 'project', name: nome, icon: r.icon || 'fa-solid fa-folder-tree', tasks: tarefas };
            } else {
                const secoes = String(r.secoes || '').split('\n').map(z => z.trim()).filter(Boolean).slice(0, 40);
                if (!secoes.length && !r.comTarefas) { showToast('Escreva pelo menos uma seção.'); nxTplFoco('#nx-tpl-r-sec'); return; }
                const L = r.legado;
                const igual = L && L.secoes === r.secoes && L.comData === r.comData && L.comTarefas === r.comTarefas;
                const content = igual ? L.content : (r.comData ? '<p><b>Data:</b> {data}</p>' : '')
                    + secoes.map(z => `<h2>${escapeHtml(z)}</h2><p><br></p>`).join('')
                    + (r.comTarefas ? '<h2>Tarefas</h2><div data-nx-tasks="1"></div><p><br></p>' : '');
                m = { kind: 'note', name: nome, icon: r.icon || 'fa-regular fa-file-lines', secoes: secoes.join('\n'), comData: !!r.comData, comTarefas: !!r.comTarefas, content };
            }
            if (!Array.isArray(state.templates)) state.templates = [];
            const idx = r.id ? state.templates.findIndex(x => x.id === r.id) : -1;
            if (idx >= 0) {
                const antigo = state.templates[idx];
                const novo = Object.assign({ id: antigo.id, createdAt: antigo.createdAt }, m, { updatedAt: new Date().toISOString() });
                state.templates[idx] = novo;
            } else state.templates.push(Object.assign({ id: 'tpl-' + Date.now(), createdAt: new Date().toISOString() }, m));
            nxTplRasc = null;
            saveState(true, true);
            nxRenderEditorModelo();
            nxRenderModelos();
            showToast((idx >= 0 ? 'Modelo atualizado: ' : 'Modelo criado: ') + nome);
        }
        function nxRenderModelos() {
            const box = document.getElementById('nx-tpl-lista'); if (!box) return;
            if (box.querySelector('.nx-tpl-form input:focus')) return;   // nao atropela o formulario aberto
            const lista = nxTodosModelos();
            if (!lista.length) { box.innerHTML = '<div class="nx-empty">Nenhum modelo ainda. Clique em <b>Criar modelo</b> para montar o primeiro.</div>'; return; }
            const hoje = _isoLocal(new Date());
            box.innerHTML = lista.map(m => {
                const sub = m.kind === 'project' ? `Projeto · ${(m.tasks || []).length} tarefas` : 'Página do Vault';
                const linha = `<div class="nx-item" style="cursor:default"><i class="${escapeHtml(m.icon || (m.kind === 'project' ? 'fa-solid fa-folder-tree' : 'fa-regular fa-file-lines'))}"></i>
                    <span class="t">${escapeHtml(m.name)}<span class="s">${sub}</span></span>
                    <span class="acts"><button onclick="nxUsarModelo('${escapeJsStr(m.id)}')">Usar</button><button title="Editar modelo" onclick="nxTplEditar('${escapeJsStr(m.id)}')"><i class="fa-solid fa-pen"></i></button><button class="del" title="Excluir modelo" onclick="nxExcluirModelo('${escapeJsStr(m.id)}')"><i class="fa-regular fa-trash-can"></i></button></span></div>`;
                const form = (nxTplUsando === m.id && m.kind === 'project') ? `<div class="nx-tpl-form">
                    <input class="nx-in" id="nx-tpl-nome" value="${escapeHtml(m.name)}" placeholder="Nome do novo projeto" maxlength="80">
                    <label class="nx-tip">Começa em <input type="date" class="nx-in" id="nx-tpl-data" value="${hoje}"></label>
                    <div class="nx-row2"><button class="nx-wide nx-primary" onclick="nxCriarDoModelo('${escapeJsStr(m.id)}')">Criar projeto</button><button class="nx-wide" onclick="nxTplUsando=null; nxRenderModelos()">Cancelar</button></div>
                </div>` : '';
                return linha + form;
            }).join('');
        }
        function nxExcluirModelo(id) {
            if (!confirm('Excluir este modelo? Os projetos e páginas já criados com ele não mudam.')) return;
            state.templates = state.templates.filter(m => m.id !== id);
            if (nxTplRasc && nxTplRasc.id === id) { nxTplRasc = null; nxRenderEditorModelo(); }
            saveState(true, true);
            nxRenderModelos();
        }
        function nxUsarModelo(id) {
            const m = nxTodosModelos().find(x => x.id === id); if (!m) return;
            if (m.kind === 'project') { nxTplUsando = id; nxRenderModelos(); setTimeout(() => { const i = document.getElementById('nx-tpl-nome'); if (i) { i.focus(); i.select(); } }, 30); return; }
            const hoje = formatDateBR(_isoLocal(new Date()));
            const nota = { id: 'note-' + Date.now(), parentId: null, title: m.name, icon: m.icon || 'fa-regular fa-file-lines',
                content: sanitizarHtml(String(m.content || '<p></p>').split('{data}').join(hoje)), expanded: true, createdAt: new Date().toISOString() };
            state.notepad.push(nota);
            saveState(true, true);
            if (appMode !== 'notepad') switchAppMode('notepad');
            renderNotepadTree();
            selectNote(nota.id);
            showToast('Página criada a partir do modelo.');
        }
        function nxCriarDoModelo(id) {
            const m = nxTodosModelos().find(x => x.id === id); if (!m) return;
            const nome = ((document.getElementById('nx-tpl-nome') || {}).value || m.name).trim().slice(0, 80) || m.name;
            const inicio = _dataIso((document.getElementById('nx-tpl-data') || {}).value) || _hoje0();
            const proj = { id: 'proj-' + Date.now(), name: nome, icon: m.icon || 'fa-solid fa-folder-tree', color: '#4272c4' };
            state.projects.push(proj);
            const hojeIso = _isoLocal(new Date());
            const agora = Date.now();
            (m.tasks || []).forEach((x, i) => {
                let due = '';
                if (x.offset !== null && x.offset !== undefined) { const d = new Date(inicio); d.setDate(d.getDate() + Number(x.offset)); due = _isoLocal(d); }
                const t = { id: 'task-' + agora + '-' + i, title: x.title, notes: x.notes || '', projectId: proj.id,
                    categoryId: (x.categoryId && state.categories.some(c => c.id === x.categoryId)) ? x.categoryId : ((state.categories[0] && state.categories[0].id) || null),
                    priority: x.priority || 'Média', progress: 0, isStarred: false, isMyDay: due === hojeIso, dueDate: due,
                    steps: (x.steps || []).map((st, k) => ({ id: 'step-' + agora + '-' + i + '-' + k, title: st, completed: false })),
                    links: [], attachments: [], createdAt: new Date().toISOString() };
                if (x.recurrence) t.recurrence = x.recurrence;
                state.tasks.push(t);
            });
            nxTplUsando = null;
            saveState(true, true);
            renderAll();
            showToast(`Projeto "${nome}" criado com ${(m.tasks || []).length} tarefas.`);
        }

        /* ---------------- Detalhes da tarefa: chips, prazo e barra ---------------- */
        function nxDtBarra() { const r = document.getElementById('detailTaskProgress'); if (r) r.style.setProperty('--p', (Number(r.value) || 0) + '%'); }
        function nxDtDecor(t) {
            if (!t) return;
            const pj = t.projectId && state.projects.find(p => p.id === t.projectId);
            const dot = document.getElementById('detailProjDot');
            if (dot) dot.style.background = (pj && pj.color) || '#4272c4';
            const pc = document.getElementById('detailProjChip'); if (pc) pc.classList.toggle('vazio', !pj);
            const prc = document.getElementById('detailPrioChip'); if (prc) prc.dataset.p = t.priority || 'Média';
            const dd = document.getElementById('detailTaskDueDate');
            if (dd) {
                dd.classList.remove('atr', 'hoje', 'amanha');
                if (t.dueDate && (Number(t.progress) || 0) < 100) {
                    const d = calculateDaysDiff(t.dueDate, getTodayDateStr());
                    if (d < 0) dd.classList.add('atr'); else if (d === 0) dd.classList.add('hoje'); else if (d === 1) dd.classList.add('amanha');
                }
            }
            nxDtBarra();
            const crescer = () => ['detailTaskTitle', 'detailTaskNotes'].forEach(id => { const el = document.getElementById(id); if (el && el.offsetParent) autoGrow(el); });
            crescer(); requestAnimationFrame(crescer); setTimeout(crescer, 80);
        }
        (function () {
            const _pd = populateDrawer;
            populateDrawer = function (t) { flushPendingDrawerEdits(); _pd(t); try { nxDtDecor(t); } catch (e) { } };
            const _ud = updateTaskFromDrawer;
            updateTaskFromDrawer = function () { _ud.apply(this, arguments); try { nxDtDecor(state.tasks.find(x => x.id === selectedTaskId)); } catch (e) { } };
            const _up = updateProgressFromDrawer;
            updateProgressFromDrawer = function (v) { _up(v); nxDtBarra(); };
        })();

        /* ---------------- Tarefas ao lado do Vault (split view) ---------------- */
        // A propria aba Tarefas (lista/Kanban e captura) divide a tela com o Vault.
        // Estado guardado no layout do editor, por usuario.
        function nxVtCfg() {
            const L = ensureLayout();
            if (!L.tarefas || typeof L.tarefas !== 'object') L.tarefas = { aberto: false };
            return L.tarefas;
        }
        function nxSplitTarefasAtivo() {
            try { return appMode === 'notepad' && !!nxVtCfg().aberto; } catch (e) { return false; }
        }
        function nxVtTarefasDaPagina(nota) {
            if (!nota) return [];
            const ids = new Set(state.tasks.filter(t => t.noteId === nota.id).map(t => t.id));
            try { nxCitadosPor(nota).tarefas.forEach(t => ids.add(t.id)); } catch (e) { }
            return state.tasks.filter(t => ids.has(t.id));
        }
        // Projeto mais presente nas tarefas da pagina aberta (ou null).
        function nxVtProjetoDaPagina() {
            const nota = selectedNoteId && state.notepad.find(n => n.id === selectedNoteId);
            const cont = {};
            nxVtTarefasDaPagina(nota).forEach(t => { if (t.projectId && state.projects.some(p => p.id === t.projectId)) cont[t.projectId] = (cont[t.projectId] || 0) + 1; });
            return Object.keys(cont).sort((x, y) => cont[y] - cont[x])[0] || null;
        }
        function nxToggleTarefasVault(forcar) {
            const c = nxVtCfg();
            c.aberto = typeof forcar === 'boolean' ? forcar : !c.aberto;
            saveState(false);
            if (c.aberto) {
                const pj = nxVtProjetoDaPagina();
                if (pj) { selectList(pj); }
            }
            nxRenderTarefasVault();
            if (c.aberto) renderCurrentView();
        }
        function nxRenderTarefasVault() {
            const mt = document.getElementById('main-tasks-view'), mn = document.getElementById('main-notepad-view');
            if (!mt || !mn) return;
            const ativo = nxSplitTarefasAtivo();
            if (ativo !== mt.classList.contains('nx-split-tasks') && selectedTaskId) closeTaskDetailDrawer();
            const btn = document.getElementById('nt-tasks-btn'); if (btn) btn.classList.toggle('nx-on', ativo);
            mt.classList.toggle('nx-split-tasks', ativo);
            mn.classList.toggle('nx-split-vault', ativo);
            const al = nxSplitAlca();
            if (ativo) {
                if (mn.nextElementSibling !== al) mn.parentNode.insertBefore(al, mn.nextSibling);
                if (al.nextElementSibling !== mt) mn.parentNode.insertBefore(mt, al.nextSibling);   // Vault | alca | Tarefas
                al.classList.add('on');
                mt.classList.remove('hidden');
                nxSplitAplicarLargura();
                const sel = document.getElementById('nx-split-filtro');
                if (sel && document.activeElement !== sel) {
                    const op = (v, t) => `<option value="${escapeHtml(v)}">${escapeHtml(t)}</option>`;
                    sel.innerHTML = op('myday', 'Meu Dia') + op('planned', 'Planejadas') + op('all', 'Todas as Tarefas')
                        + (state.projects.length ? '<optgroup label="Projetos">' + state.projects.map(p => op(p.id, p.name)).join('') + '</optgroup>' : '')
                        + (state.categories.length ? '<optgroup label="Categorias">' + state.categories.map(c => op(c.id, c.name)).join('') + '</optgroup>' : '');
                    sel.value = currentFilter;
                }
            } else {
                if (mt.nextElementSibling !== mn) mn.parentNode.insertBefore(mt, mn);               // ordem original
                al.classList.remove('on');
                mt.style.flex = ''; mn.style.flex = '';
                if (appMode !== 'tasks') mt.classList.add('hidden');
            }
        }
        /* Divisoria arrastavel entre a pagina e as tarefas. A largura das tarefas fica salva
           (fracao da area, por usuario); duplo clique volta para meio a meio. */
        function nxSplitAlca() {
            let al = document.getElementById('nx-split-handle');
            if (al) return al;
            al = document.createElement('div');
            al.id = 'nx-split-handle';
            al.className = 'nx-split-handle';
            al.title = 'Arraste para ajustar a largura (duplo clique: meio a meio)';
            al.addEventListener('mousedown', nxSplitArrastar);
            al.addEventListener('dblclick', () => { delete nxVtCfg().largura; nxSplitAplicarLargura(); saveState(false); });
            return al;
        }
        // largura = fracao da area do split (pagina + tarefas), aplicada em pixels; sem valor = meio a meio
        function nxSplitAplicarLargura() {
            const mt = document.getElementById('main-tasks-view'), mn = document.getElementById('main-notepad-view');
            const f = Number(nxVtCfg().largura);
            if (!(isFinite(f) && f >= 0.1 && f <= 0.9)) { mt.style.flex = ''; mn.style.flex = ''; return; }
            const area = mn.getBoundingClientRect().width + mt.getBoundingClientRect().width;
            if (area <= 0) return;
            const px = Math.max(320, Math.min(area - 320, Math.round(area * f)));
            mt.style.flex = `0 0 ${px}px`;
            mn.style.flex = '1 1 0';
        }
        window.addEventListener('resize', () => { try { if (nxSplitTarefasAtivo()) nxSplitAplicarLargura(); } catch (e) { } });
        function nxSplitArrastar(ev) {
            if (ev.button !== 0) return;
            ev.preventDefault();
            const al = ev.currentTarget, mt = document.getElementById('main-tasks-view'), mn = document.getElementById('main-notepad-view');
            const esq = mn.getBoundingClientRect().left, dir = mt.getBoundingClientRect().right;
            const total = dir - esq, MIN = 320;
            al.classList.add('arrastando'); document.body.classList.add('nx-redim');
            const mover = e => {
                const larg = Math.max(MIN, Math.min(total - MIN, dir - e.clientX));
                nxVtCfg().largura = larg / total;
                nxSplitAplicarLargura();
            };
            const soltar = () => {
                document.removeEventListener('mousemove', mover);
                document.removeEventListener('mouseup', soltar);
                al.classList.remove('arrastando'); document.body.classList.remove('nx-redim');
                saveState(false);
            };
            document.addEventListener('mousemove', mover);
            document.addEventListener('mouseup', soltar);
        }
        (function () {
            const _ra = renderAll; renderAll = function () { const r = _ra.apply(this, arguments); try { nxRenderTarefasVault(); } catch (e) { } return r; };
            const _rh = refreshNoteHeader; refreshNoteHeader = function () { const r = _rh.apply(this, arguments); try { nxRenderTarefasVault(); } catch (e) { } return r; };
            const _sm = switchAppMode; switchAppMode = function () {
                const r = _sm.apply(this, arguments);
                try { nxRenderTarefasVault(); if (nxSplitTarefasAtivo()) renderCurrentView(); } catch (e) { }
                return r;
            };
            const _sl = selectList; selectList = function () { const r = _sl.apply(this, arguments); try { nxRenderTarefasVault(); } catch (e) { } return r; };
        })();

        /* ---------------- Motion ao concluir tarefa ---------------- */
        const nxConcluindo = new Set();
        function nxMotionConcluir(btn) {
            const r = btn.getBoundingClientRect();
            const camada = document.createElement('div');
            camada.className = 'nx-burst';
            camada.style.left = (r.left + r.width / 2) + 'px';
            camada.style.top = (r.top + r.height / 2) + 'px';
            const cores = ['#34d399', '#7aa7f0', '#a78bfa', '#fbbf24'];
            let h = '<span class="ring"></span><span class="chk"><i class="fa-solid fa-check"></i></span>';
            for (let i = 0; i < 10; i++) {
                const a = (i / 10) * Math.PI * 2 + Math.random() * 0.4, d = 18 + Math.random() * 14;
                h += `<span class="pt" style="--x:${(Math.cos(a) * d).toFixed(1)}px;--y:${(Math.sin(a) * d).toFixed(1)}px;background:${cores[i % 4]}"></span>`;
            }
            camada.innerHTML = h;
            document.body.appendChild(camada);
            setTimeout(() => camada.remove(), 800);
        }
        (function () {
            const _orig = toggleTaskCompletion;
            toggleTaskCompletion = function (taskId) {
                if (nxConcluindo.has(taskId)) return;          // clique duplo durante a animacao
                const t = state.tasks.find(x => x.id === taskId);
                const ev = window.event;
                const btn = ev && ev.target && ev.target.closest ? ev.target.closest('button, [data-nx-act]') : null;
                const reduzir = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
                if (!t || (Number(t.progress) || 0) >= 100 || !btn || reduzir) { _orig(taskId); return; }
                nxConcluindo.add(taskId);
                nxMotionConcluir(btn);
                const linha = btn.closest('.notion-card, .nx-vt-row, .nx-tb-row, .nx-ni, .nx-item, [data-task-id]');
                if (linha) linha.classList.add('nx-concluindo');
                setTimeout(() => { nxConcluindo.delete(taskId); _orig(taskId); }, 470);
            };
        })();

        /* ---------------- Kanban: arrastar tarefas entre colunas ---------------- */
        // As colunas sao faixas de progresso: A fazer = 0, Em execucao = 1-74, Quase pronto = 75-99, Concluido = 100.
        let nxKbArrastando = null;
        function nxKbColunaDe(p) { p = Number(p) || 0; return p >= 100 ? 'done' : p >= 75 ? 'review' : p > 0 ? 'progress' : 'todo'; }
        function nxKbStart(ev, id) {
            nxKbArrastando = id;
            try { ev.dataTransfer.effectAllowed = 'move'; ev.dataTransfer.setData('text/plain', id); } catch (e) { }
            const el = ev.currentTarget; setTimeout(() => el && el.classList.add('nx-kb-drag'), 0);
        }
        function nxKbEnd(ev) {
            nxKbArrastando = null;
            if (ev.currentTarget) ev.currentTarget.classList.remove('nx-kb-drag');
            document.querySelectorAll('.nx-kb-col.nx-kb-over').forEach(c => c.classList.remove('nx-kb-over'));
        }
        function nxKbOver(ev) {
            if (!nxKbArrastando) return;
            ev.preventDefault();
            try { ev.dataTransfer.dropEffect = 'move'; } catch (e) { }
            ev.currentTarget.classList.add('nx-kb-over');
        }
        function nxKbLeave(ev) {
            const c = ev.currentTarget;
            if (!c.contains(ev.relatedTarget)) c.classList.remove('nx-kb-over');
        }
        function nxKbDrop(ev) {
            const col = ev.currentTarget;
            col.classList.remove('nx-kb-over');
            const id = nxKbArrastando || (ev.dataTransfer && ev.dataTransfer.getData('text/plain'));
            nxKbArrastando = null;
            if (!id) return;
            ev.preventDefault();
            nxKbMover(id, col.dataset.kb, { x: ev.clientX, y: ev.clientY });
        }
        // Move a tarefa para a coluna; tambem usado pelos testes.
        function nxKbMover(id, destino, ponto) {
            const t = state.tasks.find(x => x.id === id);
            if (!t || nxKbColunaDe(t.progress) === destino) return false;
            const steps = Array.isArray(t.steps) ? t.steps : [];
            const feitas = steps.length ? Math.round(steps.filter(x => x.completed).length / steps.length * 100) : null;
            if (destino === 'done') {
                t.progress = 100;
                steps.forEach(x => x.completed = true);
                if (ponto) {   // o mesmo efeito do check, no ponto onde a tarefa foi solta
                    const fake = { getBoundingClientRect: () => ({ left: ponto.x, top: ponto.y, width: 0, height: 0 }) };
                    try { nxMotionConcluir(fake); } catch (e) { }
                }
            } else if (destino === 'todo') {
                t.progress = 0;
                steps.forEach(x => x.completed = false);
            } else if (destino === 'progress') {
                t.progress = (feitas !== null && feitas > 0 && feitas < 75) ? feitas : 25;
            } else if (destino === 'review') {
                t.progress = (feitas !== null && feitas >= 75 && feitas < 100) ? feitas : 75;
            } else return false;
            saveState(true, true);
            renderAll();
            const novo = document.querySelector(`#kanban-col-${destino} .nx-kb-card[data-task-id="${CSS.escape(id)}"]`);
            if (novo) novo.classList.add('nx-kb-novo');
            if (selectedTaskId === id) { try { populateDrawer(t); } catch (e) { } }
            return true;
        }

        /* ---------------- Linha do tempo (Gantt leve) ---------------- */
        let tlDiaW = 28;
        function abrirTimeline() {
            const sel = document.getElementById('tl-proj');
            const atual = sel.value;
            sel.innerHTML = '<option value="">Todos os projetos</option>' + state.projects.map(p => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`).join('')
                + '<option value="__sem">Sem projeto</option>';
            sel.value = [...sel.options].some(o => o.value === atual) ? atual : '';
            document.getElementById('timelineModal').classList.remove('hidden');
            renderTimeline();
            setTimeout(tlHoje, 30);
        }
        function fecharTimeline() { document.getElementById('timelineModal').classList.add('hidden'); }
        function tlZoom(dir) { tlDiaW = Math.max(12, Math.min(64, tlDiaW + dir * 8)); renderTimeline(); setTimeout(tlHoje, 10); }
        function tlHoje() {
            const b = document.getElementById('tl-body'), h = b && b.querySelector('.tl-hoje');
            if (b && h) b.scrollLeft = Math.max(0, h.offsetLeft + 260 - b.clientWidth / 3);
        }
        function renderTimeline() {
            const body = document.getElementById('tl-body'), foot = document.getElementById('tl-foot');
            const pid = document.getElementById('tl-proj').value;
            const verFeitas = document.getElementById('tl-done').checked;
            const hoje = _hoje0();
            let tarefas = state.tasks.filter(t => (pid === '' || (pid === '__sem' ? !t.projectId : t.projectId === pid)) && (verFeitas || (Number(t.progress) || 0) < 100));
            const semData = tarefas.filter(t => !_dataIso(t.dueDate)).length;
            tarefas = tarefas.filter(t => _dataIso(t.dueDate));
            if (!tarefas.length) {
                body.innerHTML = '<div class="nx-empty" style="padding:30px">Nenhuma tarefa com data limite neste filtro.</div>';
                foot.textContent = semData ? `${semData} tarefa(s) sem data limite não aparecem.` : '';
                return;
            }
            const DIA = 86400000;
            const ini = d => { const c = _dataIso(String(d || '').split('T')[0]); return c || null; };
            let minD = new Date(Math.min(hoje, ...tarefas.map(t => _dataIso(t.dueDate))));
            let maxD = new Date(Math.max(hoje, ...tarefas.map(t => _dataIso(t.dueDate))));
            const S = new Date(minD); S.setDate(S.getDate() - 7);
            const E = new Date(maxD); E.setDate(E.getDate() + 14);
            const dias = Math.round((E - S) / DIA) + 1;
            const W = dias * tlDiaW;
            const pos = d => Math.round((d - S) / DIA) * tlDiaW;
            const MESES = ['jan', 'fev', 'mar', 'abr', 'mai', 'jun', 'jul', 'ago', 'set', 'out', 'nov', 'dez'];
            let fundo = '', cab = '';
            for (let i = 0; i < dias; i++) {
                const d = new Date(S); d.setDate(d.getDate() + i);
                const x = i * tlDiaW, fds = d.getDay() === 0 || d.getDay() === 6;
                fundo += `<div class="tl-day ${fds ? 'fds' : ''}" style="left:${x}px;width:${tlDiaW}px"></div>`;
                if (tlDiaW >= 18 || d.getDay() === 1) cab += `<div class="tl-dn ${+d === +hoje ? 'hj' : ''}" style="left:${x}px;width:${tlDiaW}px">${d.getDate()}</div>`;
                if (d.getDate() === 1 || i === 0) cab += `<div class="tl-mes" style="left:${x + 4}px">${MESES[d.getMonth()]} ${d.getFullYear()}</div>`;
            }
            const hojeX = pos(hoje) + Math.floor(tlDiaW / 2);
            const trilha = conteudo => `<div class="tl-track" style="width:${W}px">${fundo}<div class="tl-hoje" style="left:${hojeX}px"></div>${conteudo}</div>`;
            const grupos = [];
            if (pid === '') {
                const porProj = new Map();
                tarefas.forEach(t => { const k = t.projectId && state.projects.some(p => p.id === t.projectId) ? t.projectId : ''; if (!porProj.has(k)) porProj.set(k, []); porProj.get(k).push(t); });
                state.projects.forEach(p => { if (porProj.has(p.id)) grupos.push({ nome: p.name, itens: porProj.get(p.id) }); });
                if (porProj.has('')) grupos.push({ nome: 'Sem projeto', itens: porProj.get('') });
            } else grupos.push({ nome: null, itens: tarefas });
            let linhas = `<div class="tl-row tl-head"><div class="tl-lab">Tarefa</div><div class="tl-track" style="width:${W}px">${cab}</div></div>`;
            grupos.forEach(g => {
                if (g.nome) linhas += `<div class="tl-row grp"><div class="tl-lab"><span>${escapeHtml(g.nome)}</span></div>${trilha('')}</div>`;
                g.itens.sort((a, b) => String(a.dueDate).localeCompare(String(b.dueDate))).forEach(t => {
                    const fim = _dataIso(t.dueDate);
                    let comeco = ini(t.createdAt) || fim;
                    if (comeco > fim) comeco = fim;
                    if (comeco < S) comeco = S;
                    const feita = (Number(t.progress) || 0) >= 100;
                    const cls = feita ? 'ok' : (fim < hoje ? 'atr' : '');
                    const left = pos(comeco), largura = pos(fim) - left + tlDiaW;
                    const bar = `<div class="tl-bar ${cls}" data-id="${escapeHtml(t.id)}" style="left:${left}px;width:${largura}px" title="Prazo ${formatDateBR(t.dueDate)} - arraste para reagendar">${formatDateBR(t.dueDate).slice(0, 5)}</div>`;
                    linhas += `<div class="tl-row"><div class="tl-lab" onclick="openTaskPeek('${escapeJsStr(t.id)}')" title="${escapeHtml(t.title || '')}"><i class="${feita ? 'fa-solid fa-circle-check text-emerald-400' : 'fa-regular fa-circle text-gray-500'}"></i><span>${escapeHtml(t.title || '')}</span></div>${trilha(bar)}</div>`;
                });
            });
            body.innerHTML = `<div class="tl-grid" style="width:${W + 260}px">${linhas}</div>`;
            const atrasadas = tarefas.filter(t => (Number(t.progress) || 0) < 100 && _dataIso(t.dueDate) < hoje).length;
            foot.textContent = `${tarefas.length} tarefa(s) · ${atrasadas} atrasada(s)` + (semData ? ` · ${semData} sem data limite não aparecem` : '') + ' · arraste a barra para mudar o prazo';
        }
        // Arrastar a barra muda o prazo (um dia por coluna).
        document.addEventListener('pointerdown', e => {
            const bar = e.target.closest && e.target.closest('.tl-bar');
            if (!bar) return;
            e.preventDefault();
            const x0 = e.clientX, w0 = bar.offsetWidth;
            bar.classList.add('drag'); bar.setPointerCapture(e.pointerId);
            const t = state.tasks.find(x => x.id === bar.dataset.id);
            let delta = 0;
            const mv = ev => {
                delta = Math.round((ev.clientX - x0) / tlDiaW);
                bar.style.width = Math.max(tlDiaW, w0 + delta * tlDiaW) + 'px';
                if (t) { const d = _dataIso(t.dueDate); d.setDate(d.getDate() + delta); bar.textContent = formatDateBR(_isoLocal(d)).slice(0, 5); }
            };
            const up = () => {
                bar.removeEventListener('pointermove', mv); bar.removeEventListener('pointerup', up); bar.removeEventListener('pointercancel', up);
                bar.classList.remove('drag');
                if (t && delta) {
                    const d = _dataIso(t.dueDate); d.setDate(d.getDate() + delta);
                    t.dueDate = _isoLocal(d);
                    saveState(true, true); renderAll();
                    showToast('Prazo alterado para ' + formatDateBR(t.dueDate));
                }
                renderTimeline();
            };
            bar.addEventListener('pointermove', mv); bar.addEventListener('pointerup', up); bar.addEventListener('pointercancel', up);
        });
        document.addEventListener('keydown', e => {
            if (e.key !== 'Escape') return;
            if (!document.getElementById('timelineModal').classList.contains('hidden')) fecharTimeline();
            else if (nxPainel && !nxMen) nxFecharPainel();
        });
        window.addEventListener('resize', () => {
            const pop = document.getElementById('nx-sidepanel');
            if (pop && !pop.classList.contains('hidden')) pop.style.maxHeight = (window.innerHeight - parseInt(pop.style.top || 56, 10) - 16) + 'px';
        });

        /* ---------------- Menu lateral recolhivel ---------------- */
        function toggleSidebar(forcar) {
            const a = document.getElementById('nx-sidebar');
            if (!a) return;
            const recolher = (forcar === undefined) ? !a.classList.contains('sb-collapsed') : !!forcar;
            a.classList.toggle('sb-collapsed', recolher);
            const b = document.getElementById('sb-toggle');
            if (b) b.title = recolher ? 'Expandir menu' : 'Recolher menu';
            try { localStorage.setItem('nx-sidebar-collapsed', recolher ? '1' : '0'); } catch (e) { }
        }
        try { if (localStorage.getItem('nx-sidebar-collapsed') === '1') toggleSidebar(true); } catch (e) { }

        /* ---------------- Carregamento / feedback ---------------- */
        const _splashT0 = Date.now();
        try { document.getElementById('nx-splash-img').src = document.querySelector('header img').src; } catch (e) {}
        function splashStatus(txt) {
            const el = document.getElementById('nx-splash-text');
            if (el) el.textContent = txt;
        }
        function splashHide() {
            const sp = document.getElementById('nx-splash');
            if (!sp || sp.classList.contains('out')) return;
            // tempo minimo na tela: evita um "piscar" quando o carregamento e instantaneo
            setTimeout(() => { sp.classList.add('out'); setTimeout(() => sp.remove(), 500); },
                Math.max(0, 700 - (Date.now() - _splashT0)));
        }
        // Rede de seguranca: nunca deixa o app preso na tela de carregamento.
        setTimeout(() => splashStatus('Demorando mais que o normal...'), 8000);
        setTimeout(splashHide, 15000);

        function nxToast(msg) {
            let box = document.getElementById('nx-toasts');
            if (!box) { box = document.createElement('div'); box.id = 'nx-toasts'; document.body.appendChild(box); }
            const t = document.createElement('div'); t.className = 'nx-toast';
            const ic = document.createElement('i'); ic.className = 'fa-solid fa-circle-check';
            const tx = document.createElement('span'); tx.textContent = msg;
            t.append(ic, tx); box.appendChild(t);
            setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 300); }, 2600);
        }

        async function initNativeApp() {
            if (isLoadedFromDisk || isInitializing) return;
            isInitializing = true;

            // O WebView2 injeta o objeto "api" ANTES de popular seus métodos.
            // Esperar só por window.pywebview.api passa cedo demais e a chamada
            // seguinte estoura "is not a function". Aqui esperamos o método real.
            let attempts = 0;
            while (attempts < 300) {
                if (window.pywebview && window.pywebview.api &&
                    typeof window.pywebview.api.load_state_from_disk === 'function') {
                    break;
                }
                await new Promise(res => setTimeout(res, 50));
                attempts++;
            }

            const apiPronta = !!(window.pywebview && window.pywebview.api &&
                typeof window.pywebview.api.load_state_from_disk === 'function');

            if (!apiPronta) {
                // A ponte pode simplesmente estar demorando. Em vez de desistir
                // de vez, renderiza a interface em modo somente-leitura e segue
                // tentando em segundo plano: assim que a API subir, recarrega.
                dbBlocked = true;
                dbBlockedReason = "Aguardando a ponte com o Python...";
                setDbPathLabel("Conectando ao backend...", true);
                isInitializing = false;
                if (!bootFallbackRendered) {
                    bootFallbackRendered = true;
                    sanitizeState();
                    renderProfile();
                    renderAll();
                }
                splashHide();
                mostrarAvisoConexao();
                aguardarPonteEmSegundoPlano();
                return;
            }

            splashStatus('Conectando à sua conta...');
            // Sem conta conectada, o app abre na tela de entrada em vez de
            // carregar direto — assim o usuário final só precisa de e-mail e senha.
            try {
                const st = await window.pywebview.api.cloud_status();
                cloudInfo = st;
                if (st.configured && !st.signedIn && !modoLocalEscolhido) {
                    isInitializing = false;
                    mostrarGate();
                    return;
                }
            } catch (e) { /* sem status: segue como app local */ }

            esconderGate();

            try {
                const dbPath = await window.pywebview.api.get_db_path();
                if (dbPath) setDbPathLabel(dbPath, false);
            } catch (e) { /* rótulo é cosmético; segue o carregamento */ }

            try {
                const ver = await window.pywebview.api.get_app_version();
                const badge = document.getElementById('app-version-badge');
                if (ver && badge) badge.innerText = ver;
            } catch (e) { /* idem */ }

            /* Migracao e atualizacao: ambas silenciosas e nao-bloqueantes.
               A checagem de versao no Python leva ~6s, entao consultamos
               algumas vezes em vez de uma so. */
            try { avisarMigracao(null); } catch (e) { /* cosmetico */ }
            try { setTimeout(checarSegurancaDaConexao, 8000); } catch (e) { }
            try {
                let tentativas = 0;
                const t = setInterval(async () => {
                    tentativas++;
                    const r = await verificarAtualizacao(false);
                    if (r || tentativas >= 8) clearInterval(t);
                }, 3000);
            } catch (e) { /* cosmetico */ }

            splashStatus('Sincronizando seus dados...');
            try {
                let res = await window.pywebview.api.load_state_from_disk();

                // Compatibilidade: versões antigas devolviam a string crua.
                if (typeof res === 'string') {
                    res = { status: 'ok', data: res };
                }
                if (!res || typeof res !== 'object') {
                    throw new Error("Resposta inesperada do backend.");
                }

                if (res.file) setDbPathLabel(res.file, false);

                if (res.status === 'ok' || res.status === 'empty') {
                    if (res.data) {
                        let parsed = res.data;
                        if (typeof parsed === 'string') {
                            parsed = JSON.parse(parsed);
                            if (typeof parsed === 'string') parsed = JSON.parse(parsed);
                        }
                        if (parsed && typeof parsed === 'object') applyLoadedData(parsed);
                    }

                    isLoadedFromDisk = true;      // só aqui a gravação é liberada
                    dbBlocked = false;
                    dbBlockedReason = '';
                    isInitializing = false;
                    if (reconexaoTimer) { clearInterval(reconexaoTimer); reconexaoTimer = null; }
                    esconderAvisoConexao();

                    if (res.account) { cloudInfo = res.account; cloudInfo.lastSync = (res.cloud || {}).at; pintarBadgeNuvem(); }
                    finalizeInit(false, res.recovered, null, res.cloud);
                    return;
                }

                // status 'corrupt' ou 'error'
                dbBlocked = true;
                dbBlockedReason = res.message || "Não foi possível ler o banco de dados.";
                setDbPathLabel("ERRO AO LER O BANCO — gravação desativada", true);
                isInitializing = false;
                finalizeInit(true, false, res.quarantine);

            } catch (err) {
                console.error("Erro na inicialização nativa:", err);
                // IMPORTANTE: não marcar isLoadedFromDisk aqui. Destravar a
                // gravação após uma falha de leitura é justamente o que fazia
                // o app sobrescrever o banco com um estado vazio.
                dbBlocked = true;
                dbBlockedReason = String(err && err.message ? err.message : err);
                setDbPathLabel("ERRO AO LER O BANCO — gravação desativada", true);
                isInitializing = false;
                finalizeInit(true);
            }
        }

        /* Só escreve na barra em caso de ERRO. No estado normal quem manda é
           pintarBadgeNuvem(), para não reaparecer o caminho do arquivo local. */
        function setDbPathLabel(texto, isErro) {
            const el = document.getElementById('db-filepath-text');
            if (!el || !isErro) return;
            el.innerText = texto;
            el.classList.remove('hidden');
            el.style.color = '#fb7185';
        }

        function applyLoadedData(parsed) {
            if (!parsed || typeof parsed !== 'object') return;

            if (parsed.data && typeof parsed.data === 'object') parsed = parsed.data;
            if (parsed.state && typeof parsed.state === 'object') parsed = parsed.state;

            if (Array.isArray(parsed)) {
                state.tasks = parsed;
            } else {
                const tasksList = parsed.tasks || parsed.tarefas || parsed.items;
                if (Array.isArray(tasksList)) state.tasks = tasksList;

                const catList = parsed.categories || parsed.categorias;
                if (Array.isArray(catList) && catList.length > 0) state.categories = catList;

                const projList = parsed.projects || parsed.projetos;
                if (Array.isArray(projList) && projList.length > 0) state.projects = projList;

                const noteList = parsed.notepad || parsed.notes || parsed.vault;
                if (Array.isArray(noteList) && noteList.length > 0) state.notepad = noteList;

                const prof = parsed.userProfile || parsed.profile;
                if (prof && typeof prof === 'object') state.userProfile = { ...state.userProfile, ...prof };

                // Abas e divisoes do Vault + modo da ultima sessao (ensureLayout valida os ids).
                if (parsed.editorLayout && typeof parsed.editorLayout === 'object' && Array.isArray(parsed.editorLayout.panes)) {
                    state.editorLayout = parsed.editorLayout;
                }
                if (parsed.uiMode === 'notepad' || parsed.uiMode === 'tasks') state.uiMode = parsed.uiMode;
                if (Array.isArray(parsed.templates)) state.templates = parsed.templates;
            }
        }

        /* Carrega o avatar DEPOIS que a tela já está montada. Se ele for grande
           (bancos antigos guardavam a imagem original, de vários MB), reduz e
           regrava a versão leve — o app se conserta sozinho na primeira abertura. */
        async function carregarAvatarSobDemanda() {
            try {
                if (!window.pywebview || !window.pywebview.api ||
                    typeof window.pywebview.api.get_avatar !== 'function') return;

                const dado = await window.pywebview.api.get_avatar();
                if (!dado) return;

                avatarDataUri = dado;
                renderProfile();

                // ~700 KB em base64: acima disso vale reduzir de vez.
                if (dado.length > 700000) {
                    const menor = await reduzirImagem(dado, 256);
                    if (menor && menor.length < dado.length) {
                        avatarDataUri = menor;
                        state.userProfile.avatar = menor;   // o Python separa de novo
                        renderProfile();
                        saveState(false, true);
                        console.info('NEXUS: avatar reduzido de',
                            Math.round(dado.length/1024), 'KB para', Math.round(menor.length/1024), 'KB');
                    }
                }
            } catch (e) {
                console.warn('Falha ao carregar avatar:', e);
            }
        }

        function reduzirImagem(dataUri, maxDim) {
            return new Promise(resolve => {
                try {
                    const img = new Image();
                    img.onload = () => {
                        try {
                            let { width, height } = img;
                            const escala = Math.min(1, maxDim / Math.max(width, height));
                            width = Math.max(1, Math.round(width * escala));
                            height = Math.max(1, Math.round(height * escala));
                            const cv = document.createElement('canvas');
                            cv.width = width; cv.height = height;
                            cv.getContext('2d').drawImage(img, 0, 0, width, height);
                            resolve(cv.toDataURL('image/jpeg', 0.85));
                        } catch (e) { resolve(null); }
                    };
                    img.onerror = () => resolve(null);
                    img.src = dataUri;
                } catch (e) { resolve(null); }
            });
        }

        function finalizeInit(falhou = false, recuperado = false, quarentena = null, nuvem = null) {
            requestAnimationFrame(splashHide);
            bootFallbackRendered = true;
            sanitizeState();
            renderProfile();
            renderAll();
            if (!falhou && state.uiMode === 'notepad' && appMode !== 'notepad') switchAppMode('notepad');

            if (falhou) {
                const lbl = document.getElementById('status-save-label');
                const dot = document.getElementById('status-dot-indicator');
                if (lbl) lbl.innerText = "Gravação desativada";
                if (dot) dot.className = "w-2 h-2 rounded-full bg-rose-500 shadow-sm";

                const extra = quarentena
                    ? `\n\nO arquivo problemático foi preservado em:\n${quarentena}`
                    : '';
                setTimeout(() => alert(
                    "Não foi possível carregar o banco de dados.\n\n" +
                    dbBlockedReason + extra +
                    "\n\nA gravação foi DESATIVADA para não sobrescrever seus dados. " +
                    "Corrija o arquivo e reabra o NEXUS."
                ), 300);
                return;
            }

            const total = state.tasks.length;
            const notas = state.notepad.length;
            if (cloudInfo && cloudInfo.signedIn) {
                // Com conta, a barra fala da NUVEM (mesmo padrão do Cogni).
                const mapa = { pulled: 'atualizado', pushed: 'enviado', seeded: 'enviado', in_sync: 'sincronizado' };
                marcarEventoNuvem(mapa[(nuvem || {}).state] || 'sincronizado');
            } else {
                showAutoSaveUI(recuperado
                    ? `Restaurado do backup (${total} tarefas)`
                    : `Banco carregado (${total} tarefas, ${notas} notas)`);
            }

            // Interface já está na tela: agora sim busca a imagem do perfil.
            setTimeout(carregarAvatarSobDemanda, 50);
            setTimeout(atualizarStatusNuvem, 120);

            if (nuvem && nuvem.state) {
                const rotulos = {
                    pulled:  `Dados atualizados da nuvem (${nuvem.items || 0} itens)`,
                    pushed:  `Nuvem atualizada com esta máquina (${nuvem.items || 0} itens)`,
                    seeded:  'Primeira sincronização concluída',
                    in_sync: 'Tudo sincronizado com a nuvem',
                };
                if (rotulos[nuvem.state]) showToast(rotulos[nuvem.state]);
                else if (nuvem.state === 'conflict') avisarConflitoNuvem(nuvem);
                else if (nuvem.state === 'auth_error') showToast('Nuvem: ' + (nuvem.message || 'sessão expirada.'));
                else if (nuvem.state === 'push_failed' || nuvem.state === 'error')
                    showToast('Sem conexão com a nuvem — salvo apenas nesta máquina.');
            }

            // Monitor de prazos e atualizacao do icone da barra de tarefas
            try { checkDeadlinesAndNotify(false); } catch (e) { console.warn("Erro ao checar prazos:", e); }
        }

        window.addEventListener('pywebviewready', initNativeApp);
        document.addEventListener('DOMContentLoaded', () => {
            setTimeout(initNativeApp, 100);
            // Checagem periodica a cada 5 minutos
            setInterval(() => {
                if (isLoadedFromDisk && !dbBlocked) {
                    checkDeadlinesAndNotify(false);
                }
            }, 5 * 60 * 1000);
        });

        function saveState(showVisualIndicator = true, immediate = false) {
            if (dbBlocked) {
                console.warn("Salvamento bloqueado: falha ao ler o banco.", dbBlockedReason);
                return;
            }
            if (!isLoadedFromDisk) {
                console.warn("Salvamento bloqueado: o aplicativo ainda está lendo o banco do disco.");
                return;
            }
            try { if (processarRecorrencias()) setTimeout(renderAll, 0); } catch (e) { console.warn('Recorrencia:', e); }
            if (saveStateTimeout) clearTimeout(saveStateTimeout);
            if (immediate) {
                executeDiskSave(showVisualIndicator);
            } else {
                saveStateTimeout = setTimeout(() => {
                    executeDiskSave(showVisualIndicator);
                }, 600);
            }
        }

        function executeDiskSave(showVisualIndicator = true) {
            if (!isLoadedFromDisk || dbBlocked) return;
            try {
                const jsonStr = JSON.stringify(state);
                if (window.pywebview && window.pywebview.api &&
                    typeof window.pywebview.api.save_state_to_disk === 'function') {
                    window.pywebview.api.save_state_to_disk(jsonStr).then((res) => {
                        if (res && res.status === 'success') {
                            if (res.lastSync) cloudInfo.lastSync = res.lastSync;
                            // "cloud" diz se a nuvem aceitou; sem rede vira offline.
                            if (cloudInfo.signedIn) {
                                marcarEventoNuvem(res.cloud === 'success' ? 'enviado' : 'offline');
                            } else if (showVisualIndicator) {
                                showAutoSaveUI();
                            }
                            // Reavalia prazos e taskbar overlay
                            try { checkDeadlinesAndNotify(false); } catch (e) { }
                        } else {
                            const detalhe = (res && res.message) ? res.message : 'motivo desconhecido';
                            console.error("Falha ao gravar:", detalhe);
                            const lbl = document.getElementById('status-save-label');
                            const dot = document.getElementById('status-dot-indicator');
                            if (lbl) lbl.innerText = "ERRO ao salvar";
                            if (dot) dot.className = "w-2 h-2 rounded-full bg-rose-500 shadow-sm";
                        }
                    }).catch(err => console.error("Disk save error:", err));
                }
            } catch (e) { console.error("Disk save error:", e); }
        }

        // Garante que uma gravação pendente não se perca ao fechar a janela.
        window.addEventListener('beforeunload', () => {
            if (isLoadedFromDisk && !dbBlocked && saveStateTimeout) {
                clearTimeout(saveStateTimeout);
                executeDiskSave(false);
            }
        });

        function showAutoSaveUI(overrideText = null) {
            const lbl = document.getElementById('status-save-label');
            const dot = document.getElementById('status-dot-indicator');
            if (lbl) {
                if (overrideText) {
                    lbl.innerText = overrideText;
                } else {
                    const now = new Date();
                    const timeStr = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}:${String(now.getSeconds()).padStart(2, '0')}`;
                    lbl.innerText = `Salvo às ${timeStr}`;
                }
            }
            if (dot) {
                dot.className = "w-2 h-2 rounded-full bg-emerald-500 shadow-sm";
            }
        }

        function renderAll() {
            renderSidebarCategories();
            renderSidebarProjects();
            renderBadges();
            if (appMode === 'tasks' || nxSplitTarefasAtivo()) {
                if (currentViewMode === 'list') renderTasksList();
                else if (currentViewMode === 'kanban') renderKanbanView();
            }
            if (appMode !== 'tasks') renderNotepadTree();
            try { checkDeadlinesAndNotify(false); } catch (e) { }
            try { atualizarQuadrosDeTarefas(); } catch (e) { }
        }

        /* O avatar não vive mais dentro de state (nem do tasks_db.json).
           Fica nesta variável, carregada depois que a tela já apareceu. */
        let avatarDataUri = null;
        const AVATAR_MARKER = '@file';

        function getAvatarSrc() {
            const p = state.userProfile || {};
            if (avatarDataUri) return avatarDataUri;
            // Avatar recém-escolhido, ainda não gravado
            if (typeof p.avatar === 'string' && p.avatar && p.avatar !== AVATAR_MARKER) return p.avatar;
            return null;
        }

        /* Nome exibido: o que a conta definiu; senao a parte do e-mail antes do @;
           senao "Usuario". NUNCA um nome fixo no codigo - antes, toda conta sem
           nome aparecia como "Caio / DEV". */
        function nomeDoPerfil() {
            const p = state.userProfile || {};
            const nome = (p.name || '').trim();
            if (nome) return nome;
            const email = (typeof cloudInfo !== 'undefined' && cloudInfo && cloudInfo.email) || '';
            const local = String(email).split('@')[0].trim();
            return local || 'Usuário';
        }

        function renderProfile() {
            const p = state.userProfile || {};
            const initEl = document.getElementById('profile-initials-sidebar');
            const imgEl = document.getElementById('profile-avatar-img');
            const btn = document.getElementById('header-profile-btn');
            if (btn) btn.title = 'Perfil: ' + nomeDoPerfil() + (p.subtitle ? ' · ' + p.subtitle : '');

            const avatarSrc = getAvatarSrc();
            if (avatarSrc && imgEl) {
                imgEl.src = avatarSrc;
                imgEl.classList.remove('hidden');
                if (initEl) initEl.classList.add('hidden');
            } else {
                if (imgEl) imgEl.classList.add('hidden');
                if (initEl) {
                    initEl.classList.remove('hidden');
                    const parts = nomeDoPerfil().split(' ');
                    initEl.innerText = parts.length > 1 ? (parts[0][0] + parts[1][0]).toUpperCase() : (parts[0].slice(0, 2)).toUpperCase();
                }
            }
        }

        function openProfileModal() {
            const p = state.userProfile || {};
            document.getElementById('profileNameInput').value = p.name || '';
            document.getElementById('profileNameInput').placeholder = nomeDoPerfil();
            document.getElementById('profileSubtitleInput').value = p.subtitle || '';
            tempProfileAvatar = getAvatarSrc();
            updateModalAvatarPreview();
            const box = document.getElementById('profileAccountBox');
            const em = document.getElementById('profileAccountEmail');
            if (box && em) {
                if (cloudInfo && cloudInfo.signedIn) {
                    em.innerText = cloudInfo.email || '';
                    box.classList.remove('hidden');
                } else {
                    box.classList.add('hidden');
                }
            }
            document.getElementById('profileModal').classList.remove('hidden');
        }

        function handleProfileAvatarUpload(event) {
            const file = event.target.files && event.target.files[0];
            if (!file) return;

            const reader = new FileReader();
            reader.onload = function(e) {
                const img = new Image();
                img.onload = function() {
                    const canvas = document.createElement('canvas');
                    const maxDim = 256;
                    let width = img.width;
                    let height = img.height;

                    if (width > height) {
                        if (width > maxDim) {
                            height = Math.round((height * maxDim) / width);
                            width = maxDim;
                        }
                    } else {
                        if (height > maxDim) {
                            width = Math.round((width * maxDim) / height);
                            height = maxDim;
                        }
                    }

                    canvas.width = width;
                    canvas.height = height;
                    const ctx = canvas.getContext('2d');
                    ctx.drawImage(img, 0, 0, width, height);

                    tempProfileAvatar = canvas.toDataURL('image/jpeg', 0.85);
                    updateModalAvatarPreview();
                };
                img.src = e.target.result;
            };
            reader.readAsDataURL(file);
        }

        function removeProfileAvatar() {
            tempProfileAvatar = null;
            const fileInput = document.getElementById('profileAvatarInput');
            if (fileInput) fileInput.value = '';
            updateModalAvatarPreview();
        }

        function updateModalAvatarPreview() {
            const name = document.getElementById('profileNameInput').value || nomeDoPerfil();
            const initialsEl = document.getElementById('modalAvatarInitials');
            const imgEl = document.getElementById('modalAvatarPreview');
            const removeBtn = document.getElementById('removeAvatarBtn');

            if (tempProfileAvatar) {
                imgEl.src = tempProfileAvatar;
                imgEl.classList.remove('hidden');
                initialsEl.classList.add('hidden');
                if (removeBtn) removeBtn.classList.remove('hidden');
            } else {
                imgEl.classList.add('hidden');
                initialsEl.classList.remove('hidden');
                if (removeBtn) removeBtn.classList.add('hidden');

                const parts = name.trim().split(' ');
                initialsEl.innerText = parts.length > 1 ? (parts[0][0] + parts[1][0]).toUpperCase() : (parts[0].slice(0, 2)).toUpperCase();
            }
        }

        function closeProfileModal() { document.getElementById('profileModal').classList.add('hidden'); }
        
        function saveProfile() {
            if (!state.userProfile) state.userProfile = {};
            state.userProfile.name = document.getElementById('profileNameInput').value.trim();
            state.userProfile.subtitle = document.getElementById('profileSubtitleInput').value.trim();

            if (tempProfileAvatar) {
                // Vai embutido só nesta gravação; o Python move para avatar.dat.
                state.userProfile.avatar = tempProfileAvatar;
                avatarDataUri = tempProfileAvatar;
            } else {
                state.userProfile.avatar = null;
                avatarDataUri = null;
                if (window.pywebview && window.pywebview.api &&
                    typeof window.pywebview.api.clear_avatar === 'function') {
                    window.pywebview.api.clear_avatar().catch(() => {});
                }
            }

            saveState(true, true);
            renderProfile();
            closeProfileModal();
            showToast("Perfil atualizado!");
        }

        function switchAppMode(mode) {
            appMode = mode;
            if (state.uiMode !== mode) { state.uiMode = mode; saveState(false); }
            const btnTasks = document.getElementById('mode-btn-tasks');
            const btnNotepad = document.getElementById('mode-btn-notepad');
            const sideTasks = document.getElementById('sidebar-tasks-panel');
            const sideNotepad = document.getElementById('sidebar-notepad-panel');
            const mainTasks = document.getElementById('main-tasks-view');
            const mainNotepad = document.getElementById('main-notepad-view');

            if (mode === 'tasks') {
                btnTasks.className = "seg-tab flex items-center justify-center gap-2 bg-[#161616] text-white border border-white/10 transition cursor-pointer";
                btnNotepad.className = "seg-tab flex items-center justify-center gap-2 text-gray-400 hover:text-white transition cursor-pointer";
                sideTasks.classList.remove('hidden');
                sideNotepad.classList.add('hidden');
                mainTasks.classList.remove('hidden');
                mainNotepad.classList.add('hidden');
                renderTasksList();
            } else {
                btnNotepad.className = "seg-tab flex items-center justify-center gap-2 bg-[#161616] text-white border border-white/10 transition cursor-pointer";
                btnTasks.className = "seg-tab flex items-center justify-center gap-2 text-gray-400 hover:text-white transition cursor-pointer";
                sideNotepad.classList.remove('hidden');
                sideTasks.classList.add('hidden');
                mainNotepad.classList.remove('hidden');
                mainTasks.classList.add('hidden');
                renderEditorPanes();
                renderNotepadTree();
                if (!selectedNoteId && state.notepad.length > 0) {
                    selectNote(state.notepad[0].id);
                }
            }
        }

        function setViewMode(mode) {
            // Ao mudar de visão, descarrega edições pendentes e fecha o painel.
            // Sem isso o Kanban abria já com a tarefa que estava aberta na Lista,
            // e o destaque ficava preso nela.
            flushPendingDrawerEdits();
            if (currentViewMode !== mode && selectedTaskId) hideTaskDetailDrawer();
            if (mode !== 'kanban') mode = 'list';
            currentViewMode = mode;
            document.getElementById('view-mode-list').className = mode === 'list' ? "px-2.5 py-1 rounded bg-[#161616] text-white border border-white/10 transition cursor-pointer" : "px-2.5 py-1 rounded text-gray-400 hover:text-white transition cursor-pointer";
            document.getElementById('view-mode-kanban').className = mode === 'kanban' ? "px-2.5 py-1 rounded bg-[#161616] text-white border border-white/10 transition cursor-pointer" : "px-2.5 py-1 rounded text-gray-400 hover:text-white transition cursor-pointer";

            document.getElementById('list-view-container').classList.toggle('hidden', mode !== 'list');
            document.getElementById('kanban-view-container').classList.toggle('hidden', mode !== 'kanban');

            if (mode === 'list') renderTasksList();
            else if (mode === 'kanban') renderKanbanView();
        }

        function selectList(id) {
            currentFilter = id;
            document.querySelectorAll('.nav-btn').forEach(btn => btn.classList.remove('active'));
            const activeBtn = document.getElementById(`nav-${id}`);
            if (activeBtn) activeBtn.classList.add('active');

            const titleEl = document.getElementById('current-list-title');
            const iconEl = document.getElementById('current-list-icon');
            const subEl = document.getElementById('current-list-subtitle');

            if (id === 'myday') {
                titleEl.innerText = "Meu Dia";
                iconEl.className = "fa-regular fa-sun text-xl text-amber-400";
                subEl.innerText = "Tarefas em foco para hoje";
            } else if (id === 'planned') {
                titleEl.innerText = "Planejadas";
                iconEl.className = "fa-regular fa-calendar-check text-xl text-sky-400";
                subEl.innerText = "Tarefas com data de conclusão";
            } else if (id === 'all') {
                titleEl.innerText = "Todas as Tarefas";
                iconEl.className = "fa-solid fa-bars-staggered text-xl text-purple-400";
                subEl.innerText = "Visão geral completa";
            } else if (id.startsWith('cat-')) {
                const cat = state.categories.find(c => c.id === id);
                titleEl.innerText = cat ? cat.name : "Categoria";
                iconEl.className = `${cat?.icon || 'fa-regular fa-folder'} text-xl text-sky-400`;
                subEl.innerText = "Filtro por Categoria";
            } else if (id.startsWith('proj-')) {
                const proj = state.projects.find(p => p.id === id);
                titleEl.innerText = proj ? proj.name : "Projeto";
                iconEl.className = `${proj?.icon || 'fa-solid fa-folder-tree'} text-xl text-purple-400`;
                subEl.innerText = "Filtro por Projeto";
            }

            renderAll();
        }

        function getFilteredTasks() {
            let list = [...state.tasks];
            const q = (document.getElementById('searchInput')?.value || '').toLowerCase().trim();
            if (q) return list.filter(t => (t.title && String(t.title).toLowerCase().includes(q)));

            const todayStr = new Date().toISOString().split('T')[0];
            // isMyDay === false = removido de propósito; vence sobre a data de hoje.
            if (currentFilter === 'myday') return list.filter(t => t.isMyDay === false ? false : (t.isMyDay === true || t.dueDate === todayStr));
            if (currentFilter === 'planned') return list.filter(t => t.dueDate);
            if (currentFilter === 'all') return list;
            if (currentFilter.startsWith('cat-')) return list.filter(t => t.categoryId === currentFilter);
            if (currentFilter.startsWith('proj-')) return list.filter(t => t.projectId === currentFilter);
            return list;
        }

        /* Redesenha a visão que está realmente na tela. Várias ações chamavam
           renderTasksList() fixo: no Kanban isso atualizava um container oculto
           e os cards ficavam com o destaque de seleção defasado, apontando para
           uma tarefa diferente da que o painel de detalhes estava exibindo. */
        function renderCurrentView() {
            if (appMode !== 'tasks') { renderNotepadTree(); if (!nxSplitTarefasAtivo()) return; }
            if (currentViewMode === 'kanban') renderKanbanView();
            else renderTasksList();
        }

        function renderTasksList() {
            const list = getFilteredTasks();
            const activeTasks = list.filter(t => (Number(t.progress) || 0) < 100);
            const doneTasks = list.filter(t => (Number(t.progress) || 0) >= 100);

            const activeContainer = document.getElementById('active-tasks-list');
            if (activeContainer) {
                activeContainer.innerHTML = activeTasks.length > 0 
                    ? activeTasks.map(t => createTaskCardHTML(t)).join('') 
                    : '<p class="text-xs text-gray-500 italic p-6 text-center">Nenhuma tarefa pendente neste filtro.</p>';
            }

            const completedSection = document.getElementById('completed-section');
            const completedContainer = document.getElementById('completed-tasks-list');
            const completedCount = document.getElementById('completed-count');

            if (doneTasks.length > 0) {
                completedSection.classList.remove('hidden');
                completedCount.innerText = doneTasks.length;
                completedContainer.innerHTML = doneTasks.map(t => createTaskCardHTML(t)).join('');
            } else {
                completedSection.classList.add('hidden');
            }
        }

        function createTaskCardHTML(t) {
            const progVal = Number(t.progress) || 0;
            const isDone = progVal >= 100;
            const cat = state.categories.find(c => c.id === t.categoryId);
            const proj = state.projects.find(p => p.id === t.projectId);
            const steps = Array.isArray(t.steps) ? t.steps : [];
            const atts = Array.isArray(t.attachments) ? t.attachments : [];
            const isBatchSelected = selectedTaskIds.has(t.id);

            let prioColor = 'text-gray-400 bg-white/5 border-white/5';
            if (t.priority === 'Urgente') prioColor = 'text-rose-400 bg-rose-500/10 border-rose-500/30';
            else if (t.priority === 'Alta') prioColor = 'text-amber-400 bg-amber-500/10 border-amber-500/30';
            else if (t.priority === 'Média') prioColor = 'text-sky-400 bg-sky-500/10 border-sky-500/30';

            let stepsHTML = '';
            if (steps.length > 0) {
                stepsHTML = `
                    <div class="mt-2 pt-2 border-t border-[#262626]/60 space-y-1" onclick="event.stopPropagation()">
                        <div class="text-[10px] text-gray-500 font-mono flex items-center justify-between mb-1">
                            <span>Etapas (${steps.filter(s=>s.completed).length}/${steps.length})</span>
                        </div>
                        ${stepsFullHtml(t.id, steps)}
                    </div>
                `;
            }

            return `
                <div onclick="handleTaskCardClick(event, '${t.id}')" class="group notion-card rounded p-3 flex flex-col gap-2 cursor-pointer select-none ${selectedTaskId === t.id ? 'selected' : ''} ${isBatchSelected ? 'bg-sky-950/30 border-[#4272c4]/50' : ''}">
                    <!-- flex-wrap + base mínima no título: quando o espaço aperta
                         (janela estreita ou painel de detalhes aberto), a fileira de
                         etiquetas desce para a linha de baixo em vez de esmagar o
                         título até sumir e vazar para fora do card. -->
                    <div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 min-w-0">
                        <div class="flex items-center gap-2.5 min-w-0" style="flex: 1 1 190px">
                            <button onclick="event.stopPropagation(); toggleTaskSelection('${t.id}')" class="w-4 h-4 rounded border ${isBatchSelected ? 'bg-[#4272c4] border-[#4272c4] text-white opacity-100' : 'border-gray-600 hover:border-sky-400 opacity-0 group-hover:opacity-100'} flex items-center justify-center transition cursor-pointer flex-shrink-0" title="Selecionar para exclusão/ações em massa">
                                ${isBatchSelected ? '<i class="fa-solid fa-check text-[9px]"></i>' : ''}
                            </button>

                            <button onclick="event.stopPropagation(); toggleTaskCompletion('${t.id}')" class="w-4 h-4 rounded-full border ${isDone ? 'bg-emerald-600 border-emerald-500 text-white' : 'border-gray-600 hover:border-sky-400'} flex items-center justify-center transition cursor-pointer flex-shrink-0">
                                ${isDone ? '<i class="fa-solid fa-check text-[9px]"></i>' : ''}
                            </button>
                            
                            <button type="button" data-task-detail-trigger="${escapeHtml(t.id)}" class="nx-dt-trigger text-xs ${isDone ? 'line-through text-gray-500' : 'text-gray-200 font-medium'} truncate min-w-0" title="${escapeHtml(t.title)}">${escapeHtml(t.title)}</button>
                        </div>

                        <div class="flex flex-wrap items-center justify-end gap-1.5 min-w-0" onclick="event.stopPropagation()">
                            ${t.priority ? `<span class="text-[10px] px-1.5 py-0.5 rounded border font-semibold whitespace-nowrap ${prioColor}">${t.priority}</span>` : ''}
                            ${cat ? `<span class="text-[10px] bg-white/5 text-gray-400 px-1.5 py-0.5 rounded border border-white/5 max-w-[45%] truncate whitespace-nowrap" title="${escapeHtml(cat.name)}"><i class="${cat.icon || 'fa-regular fa-folder'} mr-1 text-[9px]"></i>${escapeHtml(cat.name)}</span>` : ''}
                            ${proj ? `<span class="text-[10px] bg-sky-500/10 text-sky-300 px-1.5 py-0.5 rounded border border-sky-500/20 max-w-[45%] truncate whitespace-nowrap" title="${escapeHtml(proj.name)}"><i class="${proj.icon || 'fa-solid fa-folder-tree'} mr-1 text-[9px]"></i>${escapeHtml(proj.name)}</span>` : ''}
                            ${t.dueDate ? `<span class="text-[10px] text-gray-400 bg-white/5 px-1.5 py-0.5 rounded border border-white/5 whitespace-nowrap"><i class="fa-regular fa-calendar mr-1"></i>${formatDateBR(t.dueDate)}${t.recurrence ? '<i class="fa-solid fa-rotate ml-1 text-sky-400" title="Recorrente"></i>' : ''}</span>` : ''}
                            ${(() => { const nt = t.noteId && state.notepad.find(n => n.id === t.noteId); return nt ? `<span onclick="abrirNotaDaTarefa('${nt.id}')" class="text-[10px] text-sky-300 bg-sky-500/10 px-1.5 py-0.5 rounded border border-sky-500/20 max-w-[45%] truncate whitespace-nowrap cursor-pointer hover:text-white" title="Abrir no Vault: ${escapeHtml(nt.title || '')}"><i class="fa-solid fa-book-bookmark mr-1 text-[9px]"></i>${escapeHtml(nt.title || 'Nota')}</span>` : ''; })()}
                            ${atts.length > 0 ? `<span class="text-[10px] text-sky-300 bg-sky-500/10 px-1.5 py-0.5 rounded border border-sky-500/20 whitespace-nowrap" title="${escapeHtml(atts.map(a => a.name).join(', '))}"><i class="fa-solid fa-paperclip mr-1"></i>${atts.length} · ${formatarTamanho(atts.reduce((s,a)=>s+(Number(a.size)||0),0))}</span>` : ''}
                            ${t.notes ? `<i class="fa-regular fa-note-sticky text-gray-500 text-xs" title="Possui anotações"></i>` : ''}
                            <button onclick="toggleTaskMyDay('${t.id}')" class="text-xs ${t.isMyDay !== false ? 'text-amber-400' : 'text-gray-600 hover:text-amber-300'} transition cursor-pointer p-0.5" title="${t.isMyDay !== false ? 'Remover do Meu Dia' : 'Adicionar ao Meu Dia'}">
                                <i class="fa-regular fa-sun"></i>
                            </button>
                            <button onclick="toggleTaskStar('${t.id}')" class="text-xs ${t.isStarred ? 'text-amber-400' : 'text-gray-600 hover:text-amber-300'} transition cursor-pointer p-0.5" title="Favoritar">
                                <i class="${t.isStarred ? 'fa-solid' : 'fa-regular'} fa-star"></i>
                            </button>
                        </div>
                    </div>

                    <div class="flex items-center gap-3 pt-1 min-w-0" onclick="event.stopPropagation()">
                        <span class="text-[10px] font-mono font-bold text-[#4272c4] w-7 flex-shrink-0">${progVal}%</span>
                        <div class="flex-1 min-w-0 bg-white/10 h-1.5 rounded-full overflow-hidden cursor-pointer relative" onclick="setTaskProgressFromClick(event, '${t.id}')" title="Clique para alterar o progresso da tarefa">
                            <div class="bg-[#4272c4] h-full transition-all duration-300" style="width: ${progVal}%"></div>
                        </div>
                    </div>

                    ${stepsHTML}
                </div>
            `;
        }

        /* O card da lista é horizontal (título à esquerda, fileira de badges à
           direita que não encolhe). Numa coluna estreita do Kanban isso esmaga
           o título até zero e as badges vazam. Aqui o layout é vertical:
           título primeiro, em linha inteira, e o resto abaixo. */
        function createKanbanCardHTML(t) {
            const progVal = Number(t.progress) || 0;
            const isDone = progVal >= 100;
            const cat = state.categories.find(c => c.id === t.categoryId);
            const proj = state.projects.find(p => p.id === t.projectId);
            const steps = Array.isArray(t.steps) ? t.steps : [];
            const atts = Array.isArray(t.attachments) ? t.attachments : [];
            const isBatchSelected = selectedTaskIds.has(t.id);
            const feitas = steps.filter(s => s.completed).length;

            let prioColor = 'text-gray-400 bg-white/5 border-white/10';
            if (t.priority === 'Urgente') prioColor = 'text-rose-400 bg-rose-500/10 border-rose-500/30';
            else if (t.priority === 'Alta') prioColor = 'text-amber-400 bg-amber-500/10 border-amber-500/30';
            else if (t.priority === 'Média') prioColor = 'text-sky-400 bg-sky-500/10 border-sky-500/30';

            // Etapas viram um resumo clicável em vez de uma grade que estica o card.
            const stepsHTML = steps.length > 0 ? `
                <div class="space-y-1">
                    <div class="flex items-center gap-1.5 text-[10px] text-gray-500 font-mono">
                        <i class="fa-solid fa-list-check text-[9px]"></i>
                        <span>${feitas}/${steps.length} etapas</span>
                    </div>
                    ${stepsFullHtml(t.id, steps)}
                </div>` : '';

            const badges = [
                t.priority ? `<span class="text-[10px] px-1.5 py-0.5 rounded border font-semibold ${prioColor} max-w-full truncate">${t.priority}</span>` : '',
                cat ? `<span class="text-[10px] bg-white/5 text-gray-400 px-1.5 py-0.5 rounded border border-white/10 max-w-full truncate"><i class="${cat.icon || 'fa-regular fa-folder'} mr-1 text-[9px]"></i>${escapeHtml(cat.name)}</span>` : '',
                proj ? `<span class="text-[10px] bg-sky-500/10 text-sky-300 px-1.5 py-0.5 rounded border border-sky-500/20 max-w-full truncate"><i class="${proj.icon || 'fa-solid fa-folder-tree'} mr-1 text-[9px]"></i>${escapeHtml(proj.name)}</span>` : '',
                t.dueDate ? `<span class="text-[10px] text-gray-400 bg-white/5 px-1.5 py-0.5 rounded border border-white/10 whitespace-nowrap"><i class="fa-regular fa-calendar mr-1"></i>${formatDateBR(t.dueDate)}${t.recurrence ? '<i class="fa-solid fa-rotate ml-1 text-sky-400" title="Recorrente"></i>' : ''}</span>` : '',
                atts.length > 0 ? `<span class="text-[10px] text-sky-300 bg-sky-500/10 px-1.5 py-0.5 rounded border border-sky-500/20 whitespace-nowrap" title="${escapeHtml(atts.map(a => a.name).join(', '))}"><i class="fa-solid fa-paperclip mr-1"></i>${atts.length} · ${formatarTamanho(atts.reduce((s,a)=>s+(Number(a.size)||0),0))}</span>` : '',
                `<button onclick="toggleTaskMyDay('${t.id}')" class="text-[10px] px-1.5 py-0.5 rounded border whitespace-nowrap transition cursor-pointer ${t.isMyDay !== false ? 'text-amber-300 bg-amber-500/10 border-amber-500/20 hover:bg-amber-500/20' : 'text-gray-500 bg-white/5 border-white/10 hover:text-amber-300'}" title="${t.isMyDay !== false ? 'Remover do Meu Dia' : 'Adicionar ao Meu Dia'}"><i class="fa-regular fa-sun"></i></button>`,
            ].filter(Boolean).join('');

            return `
                <div onclick="handleTaskCardClick(event, '${t.id}')" draggable="true" data-task-id="${t.id}" ondragstart="nxKbStart(event, '${t.id}')" ondragend="nxKbEnd(event)" class="nx-kb-card group notion-card rounded p-2.5 flex flex-col gap-2 cursor-pointer select-none min-w-0 ${selectedTaskId === t.id ? 'selected' : ''} ${isBatchSelected ? 'bg-sky-950/30 border-[#4272c4]/50' : ''}">

                    <div class="flex items-start gap-2 min-w-0">
                        <button onclick="event.stopPropagation(); toggleTaskCompletion('${t.id}')" class="w-4 h-4 mt-0.5 rounded-full border ${isDone ? 'bg-emerald-600 border-emerald-500 text-white' : 'border-gray-600 hover:border-sky-400'} flex items-center justify-center transition cursor-pointer flex-shrink-0" title="Concluir tarefa">
                            ${isDone ? '<i class="fa-solid fa-check text-[9px]"></i>' : ''}
                        </button>

                        <button type="button" data-task-detail-trigger="${escapeHtml(t.id)}" class="nx-dt-trigger flex-1 min-w-0 text-xs leading-snug break-words ${isDone ? 'line-through text-gray-500' : 'text-gray-100 font-medium'}" style="display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;" title="${escapeHtml(t.title)}">${escapeHtml(t.title)}</button>

                        <div class="flex items-center gap-1 flex-shrink-0" onclick="event.stopPropagation()">
                            <button onclick="toggleTaskStar('${t.id}')" class="text-xs ${t.isStarred ? 'text-amber-400' : 'text-gray-600 hover:text-amber-300'} transition cursor-pointer" title="Favoritar">
                                <i class="${t.isStarred ? 'fa-solid' : 'fa-regular'} fa-star"></i>
                            </button>
                            <button onclick="toggleTaskSelection('${t.id}')" class="w-4 h-4 rounded border ${isBatchSelected ? 'bg-[#4272c4] border-[#4272c4] text-white opacity-100' : 'border-gray-600 hover:border-sky-400 opacity-0 group-hover:opacity-100'} flex items-center justify-center transition cursor-pointer" title="Selecionar">
                                ${isBatchSelected ? '<i class="fa-solid fa-check text-[9px]"></i>' : ''}
                            </button>
                        </div>
                    </div>

                    ${badges ? `<div class="flex flex-wrap items-center gap-1 min-w-0" onclick="event.stopPropagation()">${badges}</div>` : ''}

                    ${stepsHTML}

                    <div class="flex items-center gap-2 min-w-0" onclick="event.stopPropagation()">
                        <span class="text-[10px] font-mono font-bold text-[#4272c4] flex-shrink-0">${progVal}%</span>
                        <div class="flex-1 min-w-0 bg-white/10 h-1.5 rounded-full overflow-hidden cursor-pointer" onclick="setTaskProgressFromClick(event, '${t.id}')" title="Clique para alterar o progresso">
                            <div class="bg-[#4272c4] h-full transition-all duration-300" style="width: ${progVal}%"></div>
                        </div>
                    </div>
                </div>
            `;
        }

        function handleTaskCardClick(e, taskId) {
            openTaskDetailDrawer(taskId);
        }

        function setTaskProgressFromClick(e, taskId) {
            const rect = e.currentTarget.getBoundingClientRect();
            const clickX = e.clientX - rect.left;
            const pct = Math.round((clickX / rect.width) * 100);
            const clampedPct = Math.max(0, Math.min(100, Math.round(pct / 5) * 5));
            
            const t = state.tasks.find(x => x.id === taskId);
            if (t) {
                t.progress = clampedPct;
                saveState(true, true);
                renderAll();
                if (selectedTaskId === taskId) populateDrawer(t);
            }
        }

        function toggleTaskSelection(taskId) {
            if (selectedTaskIds.has(taskId)) {
                selectedTaskIds.delete(taskId);
            } else {
                selectedTaskIds.add(taskId);
            }
            updateBatchUI();
            renderCurrentView();
        }

        function toggleCategorySelection(catId) {
            if (selectedCategoryIds.has(catId)) {
                selectedCategoryIds.delete(catId);
            } else {
                selectedCategoryIds.add(catId);
            }
            updateBatchUI();
            renderSidebarCategories();
        }

        function toggleProjectSelection(projId) {
            if (selectedProjectIds.has(projId)) {
                selectedProjectIds.delete(projId);
            } else {
                selectedProjectIds.add(projId);
            }
            updateBatchUI();
            renderSidebarProjects();
        }

        function toggleNoteSelection(noteId) {
            if (selectedNoteIds.has(noteId)) {
                selectedNoteIds.delete(noteId);
            } else {
                selectedNoteIds.add(noteId);
            }
            updateBatchUI();
            renderNotepadTree();
        }

        function clearAllSelections() {
            selectedTaskIds.clear();
            selectedCategoryIds.clear();
            selectedProjectIds.clear();
            selectedNoteIds.clear();
            updateBatchUI();
            renderAll();
        }

        function updateBatchUI() {
            const totalCount = selectedTaskIds.size + selectedCategoryIds.size + selectedProjectIds.size + selectedNoteIds.size;
            const bar = document.getElementById('batch-actions-bar');
            const countEl = document.getElementById('batch-selected-count');
            
            if (bar) {
                if (totalCount > 0) bar.classList.remove('hidden');
                else bar.classList.add('hidden');
            }

            if (countEl) {
                countEl.innerText = `${totalCount} item(ns) selecionado(s) (${selectedTaskIds.size} tarefas, ${selectedCategoryIds.size} categorias, ${selectedProjectIds.size} projetos, ${selectedNoteIds.size} notas)`;
            }
        }

        /* Meu Dia: isMyDay === false significa "removido explicitamente" e
           tem prioridade sobre a data de vencimento, senão uma tarefa que
           vence hoje voltaria sozinha para o Meu Dia depois de removida. */
        function toggleTaskMyDay(taskId) {
            const t = state.tasks.find(x => x.id === taskId);
            if (!t) return;
            const estaNoMyDay = t.isMyDay !== false;
            t.isMyDay = !estaNoMyDay;
            saveState(true, true);
            renderAll();
            if (selectedTaskId === taskId) openTaskDetailDrawer(taskId);
            showToast(t.isMyDay ? "Adicionada ao Meu Dia." : "Removida do Meu Dia.");
        }

        function batchSetMyDay(valor) {
            if (selectedTaskIds.size === 0) {
                showToast("Selecione ao menos uma tarefa.");
                return;
            }
            let n = 0;
            state.tasks.forEach(t => {
                if (selectedTaskIds.has(t.id)) { t.isMyDay = valor; n++; }
            });
            saveState(true, true);
            clearAllSelections();
            renderAll();
            showToast(valor
                ? `${n} tarefa(s) adicionada(s) ao Meu Dia.`
                : `${n} tarefa(s) removida(s) do Meu Dia.`);
        }

        function batchMarkDone() {
            if (selectedTaskIds.size === 0) return;
            state.tasks.forEach(t => {
                if (selectedTaskIds.has(t.id)) {
                    t.progress = 100;
                    if (Array.isArray(t.steps)) t.steps.forEach(s => s.completed = true);
                }
            });
            saveState(true, true);
            clearAllSelections();
            renderAll();
            showToast("Tarefas selecionadas concluídas!");
        }

        function batchDeleteSelectedItems() {
            const total = selectedTaskIds.size + selectedCategoryIds.size + selectedProjectIds.size + selectedNoteIds.size;
            if (total === 0) return;

            if (selectedTaskIds.size > 0) {
                state.tasks = state.tasks.filter(t => !selectedTaskIds.has(t.id));
            }
            if (selectedCategoryIds.size > 0) {
                state.categories = state.categories.filter(c => !selectedCategoryIds.has(c.id));
                state.tasks.forEach(t => { if (selectedCategoryIds.has(t.categoryId)) t.categoryId = null; });
            }
            if (selectedProjectIds.size > 0) {
                state.projects = state.projects.filter(p => !selectedProjectIds.has(p.id));
                state.tasks.forEach(t => { if (selectedProjectIds.has(t.projectId)) t.projectId = null; });
            }
            if (selectedNoteIds.size > 0) {
                state.notepad = state.notepad.filter(n => !selectedNoteIds.has(n.id) && !selectedNoteIds.has(n.parentId));
            }

            clearAllSelections();
            saveState(true, true);
            renderAll();
            showToast(`${total} item(ns) excluído(s) com sucesso!`);
        }

        /* =====================================================================
           BACKUP / RESTAURACAO DO BANCO INTEIRO
           O arquivo .json e uma copia fiel do `state` (o mesmo que e gravado em
           disco e na nuvem): tarefas com etapas/links/anexos/datas, categorias,
           projetos, Vault inteiro (hierarquia, icones, conteudo), perfil e
           layout do editor. CSV so e aceito na importacao (arquivos antigos).
           ===================================================================== */
        const BACKUP_FORMAT = 'nexus-backup';
        const DATA_KEYS = ['categories', 'projects', 'tasks', 'notepad'];
        const RE_DATA = /^\d{4}-\d{2}-\d{2}$/;
        const RE_ISO = /^\d{4}-\d{2}-\d{2}T/;

        /* Prazo e sempre AAAA-MM-DD. Um timestamp ISO ali (efeito do CSV antigo,
           que misturava prazo e data de criacao) vira data de criacao. */
        function normalizarDatasDaTarefa(t) {
            if (typeof t.dueDate === 'string' && RE_ISO.test(t.dueDate)) {
                t.createdAt = t.dueDate;
                t.dueDate = '';
            } else if (typeof t.dueDate === 'string' && /^\d{2}\/\d{2}\/\d{4}$/.test(t.dueDate)) {
                const [d, m, y] = t.dueDate.split('/');
                t.dueDate = `${y}-${m}-${d}`;
            } else if (typeof t.dueDate !== 'string' || (t.dueDate && !RE_DATA.test(t.dueDate))) {
                t.dueDate = '';
            }
            if (typeof t.createdAt !== 'string' || isNaN(Date.parse(t.createdAt))) t.createdAt = new Date().toISOString();
        }

        function exportDatabaseFull() {
            if (!(window.pywebview && window.pywebview.api)) { showToast("A exportação só funciona no aplicativo."); return; }
            try { flushNoteSaves(); } catch (e) { /* editor fechado */ }

            const data = JSON.parse(JSON.stringify(state));
            const hoje = new Date();
            const stamp = `${hoje.getFullYear()}-${String(hoje.getMonth() + 1).padStart(2, '0')}-${String(hoje.getDate()).padStart(2, '0')}`;
            const payload = {
                format: BACKUP_FORMAT,
                schema: 1,
                appVersion: ((document.getElementById('app-version-badge') || {}).innerText || '').trim(),
                exportedAt: hoje.toISOString(),
                account: (cloudInfo && cloudInfo.email) || '',
                counts: {
                    tasks: data.tasks.length, categories: data.categories.length,
                    projects: data.projects.length, notepad: data.notepad.length
                },
                data
            };
            window.pywebview.api.save_file_native(JSON.stringify(payload, null, 2), `NEXUS_backup_${stamp}.json`, 'json').then(res => {
                if (res && res.status === 'success') {
                    showToast(`Backup completo exportado: ${payload.counts.tasks} tarefas, ${payload.counts.notepad} notas, ${payload.counts.projects} projetos.`);
                } else if (res && res.status === 'error') {
                    showToast("Erro ao exportar: " + (res.message || ''));
                }
            }).catch(() => showToast("Erro ao exportar o backup."));
        }

        function triggerImportBackup() {
            const input = document.getElementById('csvFileInput');
            if (input) input.click();
        }

        function importDatabaseFromFile(event) {
            const file = event.target.files[0];
            event.target.value = '';
            if (!file) return;
            const reader = new FileReader();
            reader.onload = e => {
                try {
                    const incoming = parseBackupText(String(e.target.result || ''));
                    abrirImportacao(incoming, file.name);
                } catch (err) {
                    console.error("Import error:", err);
                    showToast("Não foi possível importar: " + (err && err.message ? err.message : 'arquivo inválido'));
                }
            };
            reader.readAsText(file, "UTF-8");
        }

        /* Devolve { kind, has:Set, categories, projects, tasks, notepad, extra } */
        function parseBackupText(text) {
            const t = text.replace(/^﻿/, '').trim();
            if (!t) throw new Error('arquivo vazio');
            if (t[0] === '{' || t[0] === '[') return jsonToIncoming(JSON.parse(t));
            return csvToIncoming(t);
        }

        function jsonToIncoming(obj) {
            let d = obj;
            if (Array.isArray(d)) d = { tasks: d };
            if (d.format === BACKUP_FORMAT && d.data) d = d.data;
            else {
                if (d.data && typeof d.data === 'object') d = d.data;
                if (d.state && typeof d.state === 'object') d = d.state;
            }
            const inc = { kind: 'json', has: new Set(), extra: {} };
            const pick = (...names) => { for (const n of names) if (Array.isArray(d[n])) return d[n]; return null; };
            const src = {
                categories: pick('categories', 'categorias'),
                projects: pick('projects', 'projetos'),
                tasks: pick('tasks', 'tarefas', 'items'),
                notepad: pick('notepad', 'notes', 'vault')
            };
            DATA_KEYS.forEach(k => {
                if (!src[k]) { inc[k] = []; return; }
                inc.has.add(k);
                inc[k] = src[k].filter(x => x && typeof x === 'object').map((x, i) => {
                    const c = { ...x };
                    if (!c.id) c.id = `${k === 'notepad' ? 'note' : k === 'tasks' ? 'task' : k === 'projects' ? 'proj' : 'cat'}-${Date.now()}-${i}`;
                    return c;
                });
            });
            Object.keys(d).forEach(k => { if (!DATA_KEYS.includes(k) && !['categorias', 'projetos', 'tarefas', 'items', 'notes', 'vault', 'format', 'schema'].includes(k)) inc.extra[k] = d[k]; });
            if (d.profile && !inc.extra.userProfile) inc.extra.userProfile = d.profile;
            if (!inc.has.size || DATA_KEYS.every(k => inc[k].length === 0)) throw new Error('o arquivo não contém tarefas, categorias, projetos nem notas');
            return inc;
        }

        /* CSV antigo do NEXUS: TIPO,ID,NOME_TITULO,CATEGORIA_PAI,PROJETO,PRIORIDADE,PROGRESSO,DATA,NOTAS_CONTEUDO */
        function csvToIncoming(text) {
            const lines = parseCSVLines(text);
            if (lines.length < 2 || String(lines[0][0] || '').trim().toUpperCase() !== 'TIPO') {
                throw new Error('formato não reconhecido (esperado .json do NEXUS ou o CSV exportado por ele)');
            }
            const inc = { kind: 'csv', has: new Set(['categories', 'projects', 'tasks', 'notepad']), extra: {}, categories: [], projects: [], tasks: [], notepad: [] };
            const rows = lines.slice(1).filter(r => r && r.length >= 3 && String(r[2] || '').trim());
            const tipoDe = r => String(r[0] || '').trim().toUpperCase();
            const idDe = (r, pre, i) => String(r[1] || '').trim() || `${pre}-${Date.now()}-${i}`;

            rows.forEach((r, i) => {
                const tipo = tipoDe(r);
                if (tipo === 'CATEGORIA') inc.categories.push({ id: idDe(r, 'cat', i), name: String(r[2]).trim(), icon: String(r[3] || '').trim() || 'fa-regular fa-folder' });
                else if (tipo === 'PROJETO') inc.projects.push({ id: idDe(r, 'proj', i), name: String(r[2]).trim(), icon: String(r[3] || '').trim() || 'fa-solid fa-folder-tree', color: '#4272c4' });
                else if (tipo === 'VAULT_NOTA') {
                    const criada = String(r[7] || '').trim();
                    inc.notepad.push({
                        id: idDe(r, 'note', i), parentId: String(r[3] || '').trim() || null,
                        title: String(r[2]).trim(), icon: 'fa-regular fa-file-lines',
                        content: String(r[8] || '') || '<p></p>', expanded: true,
                        createdAt: RE_ISO.test(criada) && !isNaN(Date.parse(criada)) ? criada : new Date().toISOString()
                    });
                }
            });

            // O CSV guarda categoria/projeto da tarefa pelo NOME: procura no arquivo e, se nao achar, no banco atual.
            const achar = (nome, doArquivo, doBanco) => {
                const n = String(nome || '').trim().toLowerCase();
                if (!n) return null;
                const f = x => String(x.name || '').trim().toLowerCase() === n;
                return (doArquivo.find(f) || (doBanco || []).find(f) || {}).id || null;
            };
            rows.forEach((r, i) => {
                const tipo = tipoDe(r);
                if (tipo !== 'TAREFA' && tipo !== 'TASK') return;
                const data = String(r[7] || '').trim();
                const t = {
                    id: idDe(r, 'task', i), title: String(r[2]).trim(), notes: String(r[8] || '').trim(),
                    categoryId: achar(r[3], inc.categories, state.categories),
                    projectId: achar(r[4], inc.projects, state.projects),
                    priority: String(r[5] || 'Média').trim() || 'Média',
                    progress: parseInt(String(r[6] || '0').replace('%', '')) || 0,
                    isStarred: false, isMyDay: false,
                    dueDate: RE_DATA.test(data) ? data : '',
                    steps: [], links: [], attachments: [],
                    createdAt: RE_ISO.test(data) ? data : new Date().toISOString()
                };
                inc.tasks.push(t);
            });
            return inc;
        }

        function abrirImportacao(inc, nomeArquivo) {
            const novos = k => inc[k].filter(x => !state[k].some(e => e.id === x.id)).length;
            const linha = (rot, k) => `<div class="flex justify-between bg-[#050505] border border-[#262626] rounded px-2.5 py-1.5"><span class="text-gray-400">${rot}</span><span class="text-gray-200"><b>${inc[k].length}</b> <span class="text-gray-500">(${novos(k)} novas)</span></span></div>`;
            const ov = document.createElement('div');
            ov.id = 'importModal';
            ov.className = 'fixed inset-0 bg-black/70 z-50 flex items-center justify-center p-4';
            ov.innerHTML = `
                <div class="bg-[#0a0a0a] border border-[#262626] rounded-xl w-full max-w-md p-5 space-y-3.5 text-xs shadow-2xl">
                    <h3 class="text-sm font-bold text-white flex items-center gap-2"><i class="fa-solid fa-file-import text-sky-400"></i> Importar banco de dados</h3>
                    <p class="text-gray-400 break-all">Arquivo: <span class="text-gray-200">${escapeHtml(nomeArquivo)}</span> · ${inc.kind === 'json' ? 'backup completo (.json)' : 'CSV antigo (tarefas, categorias, projetos e Vault)'}</p>
                    <div class="grid grid-cols-2 gap-2">
                        ${linha('Tarefas', 'tasks')}${linha('Notas do Vault', 'notepad')}
                        ${linha('Projetos', 'projects')}${linha('Categorias', 'categories')}
                    </div>
                    ${inc.kind === 'csv' ? '<p class="text-amber-300/90">O CSV não guarda etapas, links, anexos, favoritos nem o ícone/estado das notas. Para não perder nada no futuro, use o backup .json.</p>' : ''}
                    <p class="text-gray-400"><b class="text-gray-200">Mesclar</b>: mantém o que você já tem e adiciona o do arquivo (itens com o mesmo ID são atualizados).<br>
                    <b class="text-gray-200">Substituir tudo</b>: troca o banco atual da conta pelo conteúdo do arquivo.</p>
                    <div class="flex flex-wrap justify-end gap-2 pt-1">
                        <button id="imp-backup" class="px-3 py-1.5 rounded border border-[#262626] text-gray-300 hover:text-white">Exportar backup atual</button>
                        <button id="imp-cancel" class="px-3 py-1.5 rounded border border-[#262626] text-gray-300 hover:text-white">Cancelar</button>
                        <button id="imp-merge" class="px-3 py-1.5 rounded bg-[#4272c4] text-white font-semibold">Mesclar</button>
                        <button id="imp-replace" class="px-3 py-1.5 rounded bg-rose-600/80 text-white font-semibold">Substituir tudo</button>
                    </div>
                </div>`;
            document.body.appendChild(ov);
            const fechar = () => ov.remove();
            ov.querySelector('#imp-cancel').onclick = fechar;
            ov.querySelector('#imp-backup').onclick = () => exportDatabaseFull();
            ov.querySelector('#imp-merge').onclick = () => { fechar(); aplicarImportacao(inc, 'merge'); };
            ov.querySelector('#imp-replace').onclick = () => {
                if (!confirm('Substituir TODO o banco atual (tarefas, projetos, categorias e Vault) pelo conteúdo do arquivo?\n\nA mudança será enviada à sua conta na nuvem.')) return;
                fechar(); aplicarImportacao(inc, 'replace');
            };
        }

        function aplicarImportacao(inc, modo) {
            try { flushNoteSaves(); } catch (e) { }
            flushPendingDrawerEdits();
            hideTaskDetailDrawer();
            if (modo === 'replace') {
                DATA_KEYS.forEach(k => { if (inc.has.has(k)) state[k] = inc[k]; });
                Object.keys(inc.extra).forEach(k => {
                    if (k === 'userProfile' && inc.extra[k] && typeof inc.extra[k] === 'object') state.userProfile = { ...(state.userProfile || {}), ...inc.extra[k] };
                    else state[k] = inc.extra[k];
                });
            } else {
                DATA_KEYS.forEach(k => {
                    const mapa = new Map((state[k] || []).map(x => [x.id, x]));
                    inc[k].forEach(x => mapa.set(x.id, x));   // mesmo ID: versao do arquivo; novo: no fim
                    state[k] = [...mapa.values()];
                });
                Object.keys(inc.extra).forEach(k => {
                    if (k === 'userProfile' && inc.extra[k] && typeof inc.extra[k] === 'object') {
                        const atual = state.userProfile || {};
                        const novo = { ...inc.extra[k] };
                        Object.keys(atual).forEach(c => { if (atual[c]) novo[c] = atual[c]; });   // perfil atual vence
                        state.userProfile = novo;
                    } else if (!(k in state)) state[k] = inc.extra[k];
                });
            }

            sanitizeState();
            selectedNoteId = null;
            try { clearAllSelections(); } catch (e) { }
            try { ensureLayout(); } catch (e) { }
            saveState(true, true);
            try { renderProfile(); } catch (e) { }
            renderAll();
            showToast(`Importado: ${inc.tasks.length} tarefas, ${inc.notepad.length} notas, ${inc.projects.length} projetos, ${inc.categories.length} categorias.`);
        }

        function parseCSVLines(text) {
            const result = [];
            let row = [];
            let current = '';
            let inQuotes = false;

            for (let i = 0; i < text.length; i++) {
                const char = text[i];
                const nextChar = text[i + 1];

                if (char === '"') {
                    if (inQuotes && nextChar === '"') { current += '"'; i++; }
                    else { inQuotes = !inQuotes; }
                } else if (char === ',' && !inQuotes) {
                    row.push(current);
                    current = '';
                } else if ((char === '\r' || char === '\n') && !inQuotes) {
                    if (char === '\r' && nextChar === '\n') { i++; }
                    row.push(current);
                    if (row.some(cell => cell.trim().length > 0)) result.push(row);
                    row = [];
                    current = '';
                } else {
                    current += char;
                }
            }
            if (current || row.length > 0) {
                row.push(current);
                if (row.some(cell => cell.trim().length > 0)) result.push(row);
            }
            return result;
        }

        function renderSidebarCategories() {
            const c = document.getElementById('sidebar-categories');
            if (!c) return;
            c.innerHTML = state.categories.map(cat => {
                const isSel = selectedCategoryIds.has(cat.id);
                return `
                    <div class="group flex items-center justify-between rounded hover:bg-white/5 pr-1 ${isSel ? 'bg-sky-950/40 border border-[#4272c4]/40' : ''}">
                        <button onclick="event.stopPropagation(); toggleCategorySelection('${cat.id}')" class="w-3.5 h-3.5 ml-1 rounded border ${isSel ? 'bg-[#4272c4] border-[#4272c4] text-white opacity-100' : 'border-gray-600 hover:border-sky-400 opacity-0 group-hover:opacity-100'} flex items-center justify-center transition cursor-pointer flex-shrink-0" title="Selecionar categoria">
                            ${isSel ? '<i class="fa-solid fa-check text-[8px]"></i>' : ''}
                        </button>
                        <button title="${escapeHtml(cat.name)}" onclick="selectList('${cat.id}')" id="nav-${cat.id}" class="nav-btn notion-btn flex-1 flex items-center gap-2 px-2 py-1 rounded text-xs text-gray-300 cursor-pointer">
                            <i class="${cat.icon || 'fa-regular fa-folder'} cg-keep text-sky-400 text-xs w-4 text-center"></i>
                            <span class="flex-1 text-left truncate">${escapeHtml(cat.name)}</span>
                        </button>
                        <div class="hidden group-hover:flex items-center gap-1">
                            <button onclick="openCategoryModal('${cat.id}')" class="text-gray-500 hover:text-white p-0.5" title="Editar Categoria"><i class="fa-solid fa-pencil text-[9px]"></i></button>
                        </div>
                    </div>
                `;
            }).join('');
        }

        /* Progresso de um projeto = média do progresso das tarefas vinculadas.
           Devolve também os contadores, usados no tooltip. */
        function getProjectProgress(projId) {
            const tarefas = state.tasks.filter(t => t.projectId === projId);
            if (tarefas.length === 0) return { pct: 0, total: 0, done: 0, vazio: true };
            const soma = tarefas.reduce((acc, t) => acc + Math.max(0, Math.min(100, Number(t.progress) || 0)), 0);
            const done = tarefas.filter(t => (Number(t.progress) || 0) >= 100).length;
            return { pct: Math.round(soma / tarefas.length), total: tarefas.length, done, vazio: false };
        }

        function renderSidebarProjects() {
            const p = document.getElementById('sidebar-projects');
            if (!p) return;
            p.innerHTML = state.projects.map(proj => {
                const isSel = selectedProjectIds.has(proj.id);
                const prog = getProjectProgress(proj.id);

                let cor = '#4272c4';
                if (prog.pct >= 100) cor = '#10b981';
                else if (prog.pct === 0) cor = '#52525b';

                const tooltip = prog.vazio
                    ? 'Nenhuma tarefa neste projeto'
                    : `${prog.done} de ${prog.total} tarefa(s) concluída(s) — ${prog.pct}%`;

                return `
                    <div class="group rounded hover:bg-white/5 pr-1 ${isSel ? 'bg-sky-950/40 border border-[#4272c4]/40' : ''}">
                        <div class="flex items-center justify-between min-w-0">
                            <button onclick="event.stopPropagation(); toggleProjectSelection('${proj.id}')" class="w-3.5 h-3.5 ml-1 rounded border ${isSel ? 'bg-[#4272c4] border-[#4272c4] text-white opacity-100' : 'border-gray-600 hover:border-sky-400 opacity-0 group-hover:opacity-100'} flex items-center justify-center transition cursor-pointer flex-shrink-0" title="Selecionar projeto">
                                ${isSel ? '<i class="fa-solid fa-check text-[8px]"></i>' : ''}
                            </button>
                            <button title="${escapeHtml(proj.name)}" onclick="selectList('${proj.id}')" id="nav-${proj.id}" class="nav-btn notion-btn flex-1 min-w-0 flex items-center gap-2 px-2 py-1 rounded text-xs text-gray-300 cursor-pointer">
                                <i class="${proj.icon || 'fa-solid fa-folder-tree'} cg-keep text-purple-400 text-xs w-4 text-center flex-shrink-0"></i>
                                <span class="flex-1 text-left truncate">${escapeHtml(proj.name)}</span>
                                <span class="text-[9px] font-mono flex-shrink-0 ${prog.vazio ? 'text-gray-600' : 'text-gray-400'}">${prog.vazio ? '—' : prog.pct + '%'}</span>
                            </button>
                            <div class="hidden group-hover:flex items-center gap-1 flex-shrink-0">
                                <button onclick="openProjectModal('${proj.id}')" class="text-gray-500 hover:text-white p-0.5" title="Editar Projeto"><i class="fa-solid fa-pencil text-[9px]"></i></button>
                            </div>
                        </div>
                        <div class="mx-2 mb-1 h-1 bg-white/10 rounded-full overflow-hidden" title="${escapeHtml(tooltip)}">
                            <div class="h-full rounded-full transition-all duration-300" style="width:${prog.pct}%;background-color:${cor}"></div>
                        </div>
                    </div>
                `;
            }).join('');
        }

        function createNewTaskFromInput() {
            const input = document.getElementById('quickTaskInput');
            const title = input.value.trim();
            if (!title) return;

            const newTask = {
                id: 'task-' + Date.now(),
                title: title,
                notes: '',
                categoryId: currentFilter.startsWith('cat-') ? currentFilter : (state.categories[0]?.id || null),
                projectId: currentFilter.startsWith('proj-') ? currentFilter : null,
                priority: 'Média',
                progress: 0,
                isStarred: false,
                isMyDay: true,
                dueDate: currentFilter === 'planned' ? new Date().toISOString().split('T')[0] : '',
                steps: [],
                links: [],
                attachments: [],
                createdAt: new Date().toISOString()
            };

            state.tasks.unshift(newTask);
            saveState(true, true);
            input.value = '';
            renderAll();
            nxToast('Tarefa criada');
        }

        function toggleTaskCompletion(taskId) {
            const t = state.tasks.find(x => x.id === taskId);
            if (t) {
                t.progress = (Number(t.progress) || 0) >= 100 ? 0 : 100;
                if (Array.isArray(t.steps)) {
                    t.steps.forEach(s => s.completed = (t.progress === 100));
                }
                saveState(true, true);
                renderAll();
            }
        }

        function toggleTaskStar(taskId) {
            const t = state.tasks.find(x => x.id === taskId);
            if (t) {
                t.isStarred = !t.isStarred;
                saveState(true, true);
                renderAll();
            }
        }

        /* Etapas com o texto COMPLETO (quebra de linha, sem cortar com "..."),
           para a leitura do que fazer na tarefa. */
        function stepsFullHtml(taskId, steps) {
            return `<div class="space-y-1" onclick="event.stopPropagation()">` + steps.map((s, idx) => `
                <div class="flex items-start gap-2 p-1.5 bg-white/5 rounded hover:bg-white/10 transition text-xs">
                    <button onclick="toggleStepDirect('${taskId}', ${idx})" class="mt-0.5 w-3.5 h-3.5 rounded border ${s.completed ? 'bg-[#4272c4] border-[#4272c4] text-white' : 'border-gray-600 hover:border-sky-400'} flex items-center justify-center transition cursor-pointer flex-shrink-0">
                        ${s.completed ? '<i class="fa-solid fa-check text-[8px]"></i>' : ''}
                    </button>
                    <span class="${s.completed ? 'line-through text-gray-500' : 'text-gray-200'} min-w-0 flex-1 whitespace-pre-wrap break-words leading-snug">${escapeHtml(s.title)}</span>
                </div>`).join('') + `</div>`;
        }

        function autoGrow(el) {
            el.style.height = 'auto';
            el.style.height = (el.scrollHeight + 2) + 'px';
        }

        function toggleStepDirect(taskId, stepIndex) {
            const t = state.tasks.find(x => x.id === taskId);
            if (t && Array.isArray(t.steps) && t.steps[stepIndex]) {
                t.steps[stepIndex].completed = !t.steps[stepIndex].completed;
                const total = t.steps.length;
                const done = t.steps.filter(s => s.completed).length;
                t.progress = Math.round((done / total) * 100);
                saveState(true, true);
                renderAll();
                if (selectedTaskId === taskId) populateDrawer(t);
            }
        }

        const taskDetailPopover = document.getElementById('taskDetailPopover');
        taskDetailPopover.addEventListener('toggle', () => {
            if (taskDetailPopover.firstElementChild && !taskDetailPopover.matches(':popover-open')) closeTaskDetailDrawer(false);
        });

        function taskDetailTrigger(taskId) {
            const view = document.getElementById(currentViewMode === 'kanban' ? 'kanban-view-container' : 'list-view-container');
            return view.querySelector(`[data-task-detail-trigger="${CSS.escape(String(taskId))}"]`);
        }

        function positionTaskDetailPopover() {
            if (!taskDetailPopover.matches(':popover-open')) return;
            const card = taskDetailTrigger(selectedTaskId)?.closest('.notion-card');
            const margin = 12;
            const minTop = document.getElementById('nx-titlebar').getBoundingClientRect().bottom + 8;
            const rail = document.getElementById('nx-apprail').getBoundingClientRect();
            const rightEdge = rail.width ? rail.left : innerWidth;
            taskDetailPopover.style.maxHeight = Math.max(0, innerHeight - minTop - margin) + 'px';
            taskDetailPopover.style.maxWidth = Math.max(0, rightEdge - 2 * margin) + 'px';
            if (!card?.getClientRects().length) return;
            const anchor = card.getBoundingClientRect();
            const { width, height } = taskDetailPopover.getBoundingClientRect();
            const left = Math.min(rightEdge - width - margin, Math.max(margin, anchor.left + (anchor.width - width) / 2));
            const top = Math.min(innerHeight - height - margin, Math.max(minTop, anchor.top - height - 8));
            taskDetailPopover.style.left = left + 'px';
            taskDetailPopover.style.top = top + 'px';
        }
        const taskPopoverObserver = new ResizeObserver(positionTaskDetailPopover);
        taskPopoverObserver.observe(taskDetailPopover);
        taskPopoverObserver.observe(document.getElementById('main-tasks-view'));
        window.addEventListener('resize', positionTaskDetailPopover);
        document.addEventListener('scroll', e => {
            if (!taskDetailPopover.contains(e.target)) positionTaskDetailPopover();
        }, { capture: true, passive: true });

        function openTaskDetailDrawer(taskId) {
            // Grava o que estava sendo digitado na tarefa ANTERIOR antes de trocar.
            if (selectedTaskId && selectedTaskId !== taskId) flushPendingDrawerEdits();

            const t = state.tasks.find(x => x.id === taskId);
            if (!t) return;                 // id inválido: não mexe na seleção atual
            selectedTaskId = taskId;
            const drawer = document.getElementById('taskDetailDrawer');
            const popup = nxSplitTarefasAtivo();
            if (popup && drawer.parentElement !== taskDetailPopover) taskDetailPopover.appendChild(drawer);
            drawer.classList.remove('hidden');
            populateDrawer(t);
            renderCurrentView();
            if (popup) {
                if (!taskDetailPopover.matches(':popover-open')) taskDetailPopover.showPopover();
                positionTaskDetailPopover();
            }
        }

        function hideTaskDetailDrawer() {
            selectedTaskId = null;
            const drawer = document.getElementById('taskDetailDrawer');
            if (drawer.parentElement === taskDetailPopover) {
                if (taskDetailPopover.matches(':popover-open')) taskDetailPopover.hidePopover();
                document.getElementById('main-tasks-view').appendChild(drawer);
            }
            drawer.classList.add('hidden');
        }

        function closeTaskDetailDrawer(restoreFocus = true) {
            const taskId = restoreFocus && taskDetailPopover.matches(':popover-open') ? selectedTaskId : null;
            flushPendingDrawerEdits();
            hideTaskDetailDrawer();
            renderCurrentView();
            if (taskId && nxSplitTarefasAtivo()) {
                const trigger = taskDetailTrigger(taskId);
                const focusTarget = trigger && trigger.getClientRects().length ? trigger : document.getElementById('nx-split-filtro');
                focusTarget.focus({ preventScroll: true });
            }
        }

        function populateDrawer(t) {
            document.getElementById('detailTaskTitle').value = t.title || '';
            document.getElementById('detailTaskNotes').value = t.notes || '';
            document.getElementById('detailTaskPriority').value = t.priority || 'Média';
            document.getElementById('detailTaskDueDate').value = t.dueDate || '';
            nxSyncRecDrawer(t);
            document.getElementById('detailTaskProgress').value = Number(t.progress) || 0;
            document.getElementById('detailProgressLabel').innerText = `${Number(t.progress) || 0}%`;
            document.getElementById('detailCreatedAt').innerText = `Criado em: ${formatDateBR(t.createdAt?.split('T')[0])}`;

            const noMyDay = t.isMyDay !== false;
            const mdIcon = document.getElementById('detailMyDayIcon');
            const mdLabel = document.getElementById('detailMyDayLabel');
            const mdAction = document.getElementById('detailMyDayAction');
            if (mdLabel) mdLabel.innerText = noMyDay ? 'Está no Meu Dia' : 'Não está no Meu Dia';
            if (mdIcon) mdIcon.className = noMyDay
                ? 'fa-solid fa-sun text-amber-400 flex-shrink-0'
                : 'fa-regular fa-sun text-gray-500 flex-shrink-0';
            if (mdAction) {
                mdAction.innerText = noMyDay ? 'Remover' : 'Adicionar';
                mdAction.className = noMyDay
                    ? 'text-[10px] font-semibold text-rose-300 flex-shrink-0'
                    : 'text-[10px] font-semibold text-sky-300 flex-shrink-0';
            }

            const catSelect = document.getElementById('detailTaskCategory');
            catSelect.innerHTML = state.categories.map(c => `<option value="${c.id}" ${c.id === t.categoryId ? 'selected' : ''}>${escapeHtml(c.name)}</option>`).join('');

            const projSelect = document.getElementById('detailTaskProject');
            projSelect.innerHTML = `<option value="">Nenhum Projeto</option>` + state.projects.map(p => `<option value="${p.id}" ${p.id === t.projectId ? 'selected' : ''}>${escapeHtml(p.name)}</option>`).join('');

            const steps = Array.isArray(t.steps) ? t.steps : [];
            const stepsDone = steps.filter(s => s.completed).length;
            document.getElementById('detailStepsProgress').innerText = `${stepsDone}/${steps.length}`;
            document.getElementById('detailStepsContainer').innerHTML = steps.map((s, idx) => `
                <div class="nx-dt-step ${s.completed ? 'ok' : ''}">
                    <button onclick="toggleStepDirect('${t.id}', ${idx})" class="cb" title="${s.completed ? 'Desmarcar' : 'Concluir etapa'}">${s.completed ? '<i class="fa-solid fa-check"></i>' : ''}</button>
                    <textarea rows="1" title="Clique para editar a etapa" oninput="autoGrow(this)"
                           onchange="editStepFromDrawer(${idx}, this.value)"
                           onkeydown="if(event.key==='Enter'){event.preventDefault();this.blur();}else if(event.key==='Escape'){this.value=this.defaultValue;this.blur();}"
                           class="step-edit">${escapeHtml(s.title)}</textarea>
                    <button onclick="removeStepFromDrawer(${idx})" class="rm" title="Remover etapa"><i class="fa-solid fa-xmark"></i></button>
                </div>
            `).join('');

            const _stepsBox = document.getElementById('detailStepsContainer');
            const _grow = () => _stepsBox.querySelectorAll('textarea.step-edit').forEach(autoGrow);
            _grow(); requestAnimationFrame(_grow); setTimeout(_grow, 120);

            const atts = Array.isArray(t.attachments) ? t.attachments : [];
            const totalBytes = atts.reduce((acc, a) => acc + (Number(a.size) || 0), 0);

            const contador = document.getElementById('detailAttachmentsCount');
            if (contador) {
                contador.innerText = atts.length === 0
                    ? '0'
                    : `${atts.length} · ${formatarTamanho(totalBytes)}`;
            }

            const box = document.getElementById('detailAttachmentsContainer');
            if (atts.length === 0) {
                box.innerHTML = `<div class="text-[11px] text-gray-600 italic py-1">Nenhum arquivo anexado.</div>`;
            } else {
                box.innerHTML = atts.map((a, idx) => `
                    <div class="flex items-center justify-between gap-2 p-2 bg-white/5 rounded text-xs min-w-0">
                        <div class="flex items-center gap-2.5 min-w-0 flex-1 cursor-pointer hover:text-sky-300" onclick="openNativePath('${escapeJsStr(a.path)}')" title="${escapeHtml(a.path || a.name)}">
                            <i class="${iconeDoArquivo(a.name)} text-sky-400 flex-shrink-0"></i>
                            <span class="min-w-0 flex-1">
                                <span class="block truncate">${escapeHtml(a.name)}</span>
                                <span class="block text-[10px] text-gray-500 font-mono truncate">
                                    ${extensaoDoArquivo(a.name)}${a.size ? ' · ' + formatarTamanho(a.size) : ''}
                                </span>
                            </span>
                        </div>
                        <button onclick="event.stopPropagation(); removeAttachmentFromDrawer(${idx})" class="text-gray-500 hover:text-rose-400 cursor-pointer flex-shrink-0 p-1" title="Remover anexo"><i class="fa-solid fa-xmark"></i></button>
                    </div>
                `).join('');
            }
        }

        function formatarTamanho(bytes) {
            const n = Number(bytes) || 0;
            if (n < 1024) return n + ' B';
            if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
            if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
            return (n / 1024 / 1024 / 1024).toFixed(2) + ' GB';
        }

        function extensaoDoArquivo(nome) {
            const m = String(nome || '').match(/\.([a-z0-9]+)$/i);
            return m ? m[1].toUpperCase() : 'ARQUIVO';
        }

        function iconeDoArquivo(nome) {
            const ext = String(nome || '').split('.').pop().toLowerCase();
            if (['pdf'].includes(ext)) return 'fa-regular fa-file-pdf';
            if (['doc','docx','odt','rtf'].includes(ext)) return 'fa-regular fa-file-word';
            if (['xls','xlsx','csv','ods'].includes(ext)) return 'fa-regular fa-file-excel';
            if (['ppt','pptx','odp'].includes(ext)) return 'fa-regular fa-file-powerpoint';
            if (['png','jpg','jpeg','gif','bmp','webp','svg','ico'].includes(ext)) return 'fa-regular fa-file-image';
            if (['zip','rar','7z','tar','gz'].includes(ext)) return 'fa-regular fa-file-zipper';
            if (['py','js','ts','json','xml','html','css','java','c','cpp','cs','sql','sh','bat'].includes(ext)) return 'fa-regular fa-file-code';
            if (['txt','md','log'].includes(ext)) return 'fa-regular fa-file-lines';
            if (['mp4','avi','mkv','mov','wmv'].includes(ext)) return 'fa-regular fa-file-video';
            if (['mp3','wav','ogg','flac'].includes(ext)) return 'fa-regular fa-file-audio';
            return 'fa-regular fa-file';
        }

        function toggleMyDayFromDrawer() {
            if (!selectedTaskId) return;
            toggleTaskMyDay(selectedTaskId);
        }

        function updateProgressFromDrawer(val) {
            if (!selectedTaskId) return;
            const t = state.tasks.find(x => x.id === selectedTaskId);
            if (t) {
                t.progress = Number(val);
                document.getElementById('detailProgressLabel').innerText = `${val}%`;
                saveState(true, true);
                renderAll();
            }
        }

        /* Os debounces guardam o ID e o texto do MOMENTO DA DIGITAÇÃO.
           Antes eles liam selectedTaskId só na hora de disparar: se você
           trocasse de tarefa ou fechasse o painel dentro do intervalo, a
           edição era gravada na tarefa errada ou simplesmente perdida. */
        let debounceDrawerTitle = null;
        let pendingTitleEdit = null;   // { id, value }

        function debouncedUpdateTaskTitle() {
            if (!selectedTaskId) return;
            pendingTitleEdit = { id: selectedTaskId, value: document.getElementById('detailTaskTitle').value };
            if (debounceDrawerTitle) clearTimeout(debounceDrawerTitle);
            debounceDrawerTitle = setTimeout(() => { commitTitleEdit(); renderCurrentView(); }, 500);
        }

        function commitTitleEdit() {
            if (debounceDrawerTitle) { clearTimeout(debounceDrawerTitle); debounceDrawerTitle = null; }
            if (!pendingTitleEdit) return;
            const t = state.tasks.find(x => x.id === pendingTitleEdit.id);
            if (t) { t.title = pendingTitleEdit.value; saveState(false); }
            pendingTitleEdit = null;
        }

        let debounceDrawerNotes = null;
        let pendingNotesEdit = null;   // { id, value }

        function debouncedUpdateTaskNotes() {
            if (!selectedTaskId) return;
            pendingNotesEdit = { id: selectedTaskId, value: document.getElementById('detailTaskNotes').value };
            if (debounceDrawerNotes) clearTimeout(debounceDrawerNotes);
            debounceDrawerNotes = setTimeout(commitNotesEdit, 600);
        }

        function commitNotesEdit() {
            if (debounceDrawerNotes) { clearTimeout(debounceDrawerNotes); debounceDrawerNotes = null; }
            if (!pendingNotesEdit) return;
            const t = state.tasks.find(x => x.id === pendingNotesEdit.id);
            if (t) { t.notes = pendingNotesEdit.value; saveState(false); }
            pendingNotesEdit = null;
        }

        // Grava agora o que estiver pendente (usado ao trocar de tarefa/visão).
        function flushPendingDrawerEdits() {
            commitTitleEdit();
            commitNotesEdit();
        }

        function updateTaskFromDrawer() {
            if (!selectedTaskId) return;
            const t = state.tasks.find(x => x.id === selectedTaskId);
            if (t) {
                t.categoryId = document.getElementById('detailTaskCategory').value || null;
                t.projectId = document.getElementById('detailTaskProject').value || null;
                t.priority = document.getElementById('detailTaskPriority').value;
                t.dueDate = document.getElementById('detailTaskDueDate').value;
                const rf = (document.getElementById('detailTaskRecFreq') || {}).value || '';
                if (rf) {
                    const ri = Math.max(1, Math.min(99, parseInt((document.getElementById('detailTaskRecInt') || {}).value, 10) || 1));
                    const antes = t.recurrence ? t.recurrence.freq + '/' + t.recurrence.interval : '';
                    t.recurrence = { freq: rf, interval: rf === 'weekday' ? 1 : ri };
                    if (!t.dueDate) t.dueDate = _isoLocal(new Date());
                    // Antes apagava recurNext em QUALQUER alteracao do painel: mudar a prioridade de uma
                    // tarefa recorrente ja concluida gerava outra copia a cada mudanca.
                    if (antes !== t.recurrence.freq + '/' + t.recurrence.interval && (Number(t.progress) || 0) < 100) delete t.recurNext;
                } else delete t.recurrence;
                nxSyncRecDrawer(t);
                saveState(true, true);
                renderAll();
            }
        }

        function addStepFromDrawer() {
            if (!selectedTaskId) return;
            const inp = document.getElementById('newStepInput');
            const val = inp.value.trim();
            if (!val) return;
            const t = state.tasks.find(x => x.id === selectedTaskId);
            if (t) {
                if (!Array.isArray(t.steps)) t.steps = [];
                t.steps.push({ id: 'step-' + Date.now(), title: val, completed: false });
                inp.value = '';
                saveState(true, true);
                populateDrawer(t);
                renderCurrentView();
            }
        }

        function editStepFromDrawer(idx, novoTitulo) {
            if (!selectedTaskId) return;
            const t = state.tasks.find(x => x.id === selectedTaskId);
            if (!t || !Array.isArray(t.steps) || !t.steps[idx]) return;
            const titulo = String(novoTitulo || '').trim().slice(0, 300);
            if (!titulo) { populateDrawer(t); return; }
            if (titulo === t.steps[idx].title) return;
            t.steps[idx].title = titulo;
            saveState(true, true);
            renderCurrentView();
        }

        function removeStepFromDrawer(idx) {
            if (!selectedTaskId) return;
            const t = state.tasks.find(x => x.id === selectedTaskId);
            if (t && Array.isArray(t.steps)) {
                t.steps.splice(idx, 1);
                saveState(true, true);
                populateDrawer(t);
                renderCurrentView();
            }
        }

        function pickAttachmentForTask() {
            const t = state.tasks.find(x => x.id === selectedTaskId);
            if (!t || !window.pywebview || !window.pywebview.api) return;
            window.pywebview.api.pick_file_native().then(res => {
                if (!res || res.status !== 'success' || !state.tasks.includes(t)) return;
                if (!Array.isArray(t.attachments)) t.attachments = [];
                t.attachments.push({ name: res.name, path: res.path, size: res.size });
                saveState(true, true);
                if (selectedTaskId === t.id) populateDrawer(t);
                renderCurrentView();
                showToast("Arquivo anexado!");
            });
        }

        function removeAttachmentFromDrawer(idx) {
            if (!selectedTaskId) return;
            const t = state.tasks.find(x => x.id === selectedTaskId);
            if (t && Array.isArray(t.attachments)) {
                t.attachments.splice(idx, 1);
                saveState(true, true);
                populateDrawer(t);
            }
        }

        function deleteCurrentTaskFromDrawer() {
            if (!selectedTaskId) return;
            state.tasks = state.tasks.filter(x => x.id !== selectedTaskId);
            closeTaskDetailDrawer();
            saveState(true, true);
            renderAll();
            showToast("Tarefa excluída.");
        }

        function openNativePath(p) {
            if (window.pywebview && window.pywebview.api) {
                window.pywebview.api.open_external_target(p);
            }
        }

        /* Filhos diretos, na ordem de criação. */
        function filhosDaNota(id) {
            return state.notepad.filter(n => n.parentId === id);
        }

        function contarDescendentes(id) {
            let total = 0;
            for (const f of filhosDaNota(id)) total += 1 + contarDescendentes(f.id);
            return total;
        }

        /* Caminho da raiz até a nota selecionada — usado para destacar o ramo. */
        function caminhoAteNota(id) {
            const caminho = new Set();
            let atual = state.notepad.find(n => n.id === id);
            let guarda = 0;
            while (atual && guarda++ < 200) {
                caminho.add(atual.id);
                atual = atual.parentId ? state.notepad.find(n => n.id === atual.parentId) : null;
            }
            return caminho;
        }

        function renderNotepadTree() {
            const container = document.getElementById('notepad-tree-container');
            if (!container) return;

            const idsExistentes = new Set(state.notepad.map(n => n.id));
            // Notas cujo pai foi apagado viram raiz, para não sumirem da árvore.
            const roots = state.notepad.filter(n => !n.parentId || !idsExistentes.has(n.parentId));
            const noCaminho = selectedNoteId ? caminhoAteNota(selectedNoteId) : new Set();

            container.innerHTML = roots.length
                ? roots.map(n => renderNoteTreeNode(n, 0, noCaminho)).join('')
                : '<div class="text-[11px] text-gray-600 italic px-2 py-2">Nenhuma nota ainda.</div>';

            renderNotepadRail(roots, noCaminho);
            atualizarBotaoExpandirTudo();
        }

        /* Paleta de cores dos icones das notas (10 cores simples).
           Preto fica quase invisivel no tema preto de proposito (pedido do
           usuario); ganha um contorno claro bem fino so para nao sumir. */
        const NOTE_ICON_CORES = [
            { nome: 'Branco', hex: '#ffffff' }, { nome: 'Cinza', hex: '#9ca3af' }, { nome: 'Preto', hex: '#000000' },
            { nome: 'Vermelho', hex: '#ef4444' }, { nome: 'Laranja', hex: '#f97316' }, { nome: 'Amarelo', hex: '#facc15' },
            { nome: 'Verde', hex: '#22c55e' }, { nome: 'Azul', hex: '#3b82f6' }, { nome: 'Roxo', hex: '#a855f7' }, { nome: 'Rosa', hex: '#ec4899' }
        ];
        function estiloIconeNota(n) {
            const hex = n && n.iconColor;
            if (!hex || !NOTE_ICON_CORES.some(c => c.hex === hex)) return '';   // so cores da paleta
            const contorno = hex === '#000000' ? ';text-shadow:0 0 1px rgba(255,255,255,.7),0 0 1px rgba(255,255,255,.7)' : '';
            return `style="color:${hex} !important${contorno}"`;
        }

        function _listaPlanaDoVault(roots) {
            const out = [];
            const visitar = (n, depth) => { out.push({ n, depth }); filhosDaNota(n.id).forEach(f => visitar(f, depth + 1)); };
            roots.forEach(r => visitar(r, 0));
            return out;
        }

        function renderNotepadRail(roots, noCaminho) {
            const rail = document.getElementById('notepad-rail');
            if (!rail) return;
            rail.innerHTML = _listaPlanaDoVault(roots).map(({ n, depth }) => `
                <button type="button" onclick="selectNote('${n.id}')" title="${escapeHtml(n.title || 'Sem título')}"
                        class="nx-rb ${depth ? 'sub' : ''} ${selectedNoteId === n.id ? 'on' : ''}">
                    <i class="${n.icon || 'fa-regular fa-file-lines'} cg-keep" ${estiloIconeNota(n)}></i>
                </button>`).join('');
        }

        function renderNoteTreeNode(note, depth, noCaminho) {
            const children = filhosDaNota(note.id);
            const temFilhos = children.length > 0;
            const aberto = note.expanded !== false;      // padrão: aberto
            const isSel = selectedNoteId === note.id;
            const isBatchSel = selectedNoteIds.has(note.id);
            const ocultos = temFilhos && !aberto ? contarDescendentes(note.id) : 0;

            const chevron = temFilhos
                ? `<button onclick="event.stopPropagation(); toggleNoteExpanded('${note.id}')"
                        class="note-toggle ${aberto ? '' : 'recolhido'}"
                        title="${aberto ? 'Recolher' : 'Expandir'} (${children.length} subnota${children.length > 1 ? 's' : ''})">
                        <i class="fa-solid fa-chevron-down text-[8px]"></i>
                   </button>`
                : `<span class="note-toggle-vazio"></span>`;

            return `
                <div class="note-node ${noCaminho && noCaminho.has(note.id) ? 'no-caminho' : ''}">
                    <div class="note-row-wrap">
                        <div draggable="true" data-note-id="${note.id}"
                             ondragstart="noteDragStart(event, '${note.id}')" ondragover="noteDragOver(event, '${note.id}')"
                             ondragleave="noteDragLeave(event)" ondrop="noteDrop(event, '${note.id}')" ondragend="noteDragEnd()"
                             onclick="selectNote('${note.id}')" title="${escapeHtml(note.title || 'Sem título')}" class="group notion-btn w-full flex items-center justify-between gap-1 py-1 pr-2 pl-1 rounded text-xs cursor-pointer ${isSel ? 'active' : 'text-gray-300'} ${isBatchSel ? 'bg-sky-950/40 border border-[#4272c4]/40' : ''}">
                            <div class="flex items-center gap-1.5 truncate flex-1 min-w-0">
                                ${chevron}
                                <button onclick="event.stopPropagation(); toggleNoteSelection('${note.id}')" class="w-3.5 h-3.5 rounded border ${isBatchSel ? 'bg-[#4272c4] border-[#4272c4] text-white opacity-100' : 'border-gray-600 hover:border-sky-400 opacity-0 group-hover:opacity-100'} flex items-center justify-center transition cursor-pointer flex-shrink-0" title="Selecionar nota">
                                    ${isBatchSel ? '<i class="fa-solid fa-check text-[8px]"></i>' : ''}
                                </button>
                                <i class="${note.icon || 'fa-regular fa-file-lines'} cg-keep text-sky-400 text-xs w-3.5 text-center flex-shrink-0" ${estiloIconeNota(note)}></i>
                                <span class="truncate text-xs">${escapeHtml(note.title || 'Sem título')}</span>
                                ${ocultos ? `<span class="note-badge-filhos" title="${ocultos} item(ns) recolhido(s)">${ocultos}</span>` : ''}
                            </div>
                            <div class="hidden group-hover:flex items-center gap-1 flex-shrink-0">
                                <button onclick="event.stopPropagation(); openNoteIconModalFor('${note.id}')" class="text-gray-500 hover:text-white p-0.5" title="Mudar Ícone"><i class="fa-solid fa-icons text-[9px]"></i></button>
                                <button onclick="event.stopPropagation(); addChildNote('${note.id}')" class="text-gray-500 hover:text-white p-0.5" title="Adicionar Subnota"><i class="fa-solid fa-plus text-[9px]"></i></button>
                            </div>
                        </div>
                    </div>
                    ${temFilhos && aberto
                        ? `<div class="note-children">
                               ${children.map(f => renderNoteTreeNode(f, depth + 1, noCaminho)).join('')}
                           </div>`
                        : ''}
                </div>
            `;
        }

        /* ------------------------------------------------------------------
           ARRASTAR E REPOSICIONAR NOTAS
           Soltar no terco de CIMA da linha = antes dela; no terco de BAIXO =
           depois dela; no MEIO = vira subnota. A ordem dos irmaos e a ordem
           do array state.notepad, entao reordenar e mover no array.
           ------------------------------------------------------------------ */
        let dragNoteId = null;

        function _notaEhDescendenteDe(ancestralId, id) {
            let atual = state.notepad.find(n => n.id === id);
            let guarda = 0;
            while (atual && atual.parentId && guarda++ < 200) {
                if (atual.parentId === ancestralId) return true;
                atual = state.notepad.find(n => n.id === atual.parentId);
            }
            return false;
        }

        function _limparIndicadoresDrop() {
            document.querySelectorAll('.note-drop-antes, .note-drop-depois, .note-drop-dentro')
                .forEach(el => el.classList.remove('note-drop-antes', 'note-drop-depois', 'note-drop-dentro'));
        }

        function _posicaoDoDrop(event, el) {
            const r = el.getBoundingClientRect();
            const y = event.clientY - r.top;
            if (y < r.height * 0.3) return 'antes';
            if (y > r.height * 0.7) return 'depois';
            return 'dentro';
        }

        function noteDragStart(event, noteId) {
            dragNoteId = noteId;
            event.dataTransfer.effectAllowed = 'move';
            try { event.dataTransfer.setData('text/plain', noteId); } catch (e) {}
            event.currentTarget.classList.add('note-drag-origem');
        }

        function noteDragOver(event, alvoId) {
            if (!dragNoteId || dragNoteId === alvoId || _notaEhDescendenteDe(dragNoteId, alvoId)) return;
            event.preventDefault();
            event.stopPropagation();
            event.dataTransfer.dropEffect = 'move';
            const pos = _posicaoDoDrop(event, event.currentTarget);
            _limparIndicadoresDrop();
            event.currentTarget.classList.add('note-drop-' + pos);
        }

        function noteDragLeave(event) {
            event.currentTarget.classList.remove('note-drop-antes', 'note-drop-depois', 'note-drop-dentro');
        }

        function noteDragEnd() {
            dragNoteId = null;
            _limparIndicadoresDrop();
            document.querySelectorAll('.note-drag-origem').forEach(el => el.classList.remove('note-drag-origem'));
        }

        function noteDrop(event, alvoId) {
            event.preventDefault();
            event.stopPropagation();
            const pos = _posicaoDoDrop(event, event.currentTarget);
            const id = dragNoteId;
            noteDragEnd();
            if (!id) return;
            moverNota(id, alvoId, pos);
        }

        function noteContainerDragOver(event) {
            if (!dragNoteId) return;
            event.preventDefault();
        }

        function noteContainerDrop(event) {
            event.preventDefault();
            const id = dragNoteId;
            noteDragEnd();
            if (id) moverNota(id, null, 'fim');
        }

        /* alvoId null + 'fim' = vira nota principal, no fim da lista. */
        function moverNota(id, alvoId, pos) {
            const nota = state.notepad.find(n => n.id === id);
            if (!nota || id === alvoId) return;
            if (alvoId && _notaEhDescendenteDe(id, alvoId)) {
                showToast('Uma nota não pode ir para dentro da própria subnota.');
                return;
            }
            const alvo = alvoId ? state.notepad.find(n => n.id === alvoId) : null;
            if (alvoId && !alvo) return;

            state.notepad = state.notepad.filter(n => n.id !== id);

            if (!alvo) {
                nota.parentId = null;
                state.notepad.push(nota);
            } else if (pos === 'dentro') {
                nota.parentId = alvo.id;
                alvo.expanded = true;
                // Entra como ultima subnota: depois do ultimo filho atual.
                let ultimo = -1;
                state.notepad.forEach((n, i) => { if (n.parentId === alvo.id) ultimo = i; });
                const idxAlvo = state.notepad.findIndex(n => n.id === alvo.id);
                state.notepad.splice((ultimo >= 0 ? ultimo : idxAlvo) + 1, 0, nota);
            } else {
                nota.parentId = alvo.parentId || null;
                const idxAlvo = state.notepad.findIndex(n => n.id === alvo.id);
                state.notepad.splice(pos === 'antes' ? idxAlvo : idxAlvo + 1, 0, nota);
            }

            saveState(true, true);
            renderNotepadTree();
        }

        function toggleNoteExpanded(noteId) {
            const n = state.notepad.find(x => x.id === noteId);
            if (!n) return;
            n.expanded = (n.expanded === false);   // false -> true, qualquer outro -> false
            saveState(false);                      // o estado da árvore fica gravado
            renderNotepadTree();
        }

        /* Abre todo o caminho até uma nota, para ela nunca ficar escondida. */
        function revelarNota(noteId) {
            let n = state.notepad.find(x => x.id === noteId);
            let guarda = 0;
            let mudou = false;
            while (n && n.parentId && guarda++ < 200) {
                const pai = state.notepad.find(x => x.id === n.parentId);
                if (!pai) break;
                if (pai.expanded === false) { pai.expanded = true; mudou = true; }
                n = pai;
            }
            return mudou;
        }

        function expandirOuRecolherTudo() {
            const comFilhos = state.notepad.filter(n => filhosDaNota(n.id).length > 0);
            if (comFilhos.length === 0) return;
            const algumRecolhido = comFilhos.some(n => n.expanded === false);
            comFilhos.forEach(n => { n.expanded = algumRecolhido; });
            saveState(false);
            renderNotepadTree();
        }

        function atualizarBotaoExpandirTudo() {
            const btn = document.getElementById('btn-expandir-tudo');
            if (!btn) return;
            const comFilhos = state.notepad.filter(n => filhosDaNota(n.id).length > 0);
            const algumRecolhido = comFilhos.some(n => n.expanded === false);
            btn.innerHTML = algumRecolhido
                ? '<i class="fa-solid fa-angles-down text-[9px]"></i>'
                : '<i class="fa-solid fa-angles-up text-[9px]"></i>';
            btn.title = algumRecolhido ? 'Expandir tudo' : 'Recolher tudo';
            btn.style.display = comFilhos.length ? '' : 'none';
        }

        /* ------------------------------------------------------------------
           ABAS E SPLIT VIEW DO VAULT
           state.editorLayout = { panes: [{ tabs: [ids], active: id|null }], focused: 0 }
           Ate 3 paineis lado a lado (como o VS Code), cada um com suas abas.
           selectedNoteId sempre aponta para a nota ativa do painel em foco,
           entao o resto do Vault (arvore, titulo, icone) continua igual.
           ------------------------------------------------------------------ */
        const MAX_PANES = 3;
        const paneSaveTimers = [];

        function ensureLayout() {
            let L = state.editorLayout;
            if (!L || typeof L !== 'object' || !Array.isArray(L.panes) || L.panes.length === 0) {
                L = state.editorLayout = { panes: [{ tabs: [], active: null }], focused: 0 };
            }
            const ids = new Set(state.notepad.map(n => n.id));
            // Corrige IN-PLACE: quem guardou uma referencia a um painel nao fica com um objeto velho.
            if (L.panes.length > MAX_PANES) L.panes.length = MAX_PANES;
            L.panes.forEach((p, i) => {
                if (!p || typeof p !== 'object') p = L.panes[i] = { tabs: [], active: null };
                p.tabs = Array.isArray(p.tabs) ? p.tabs.filter((id, k, a) => ids.has(id) && a.indexOf(id) === k) : [];
                if (!p.tabs.includes(p.active)) p.active = p.tabs[p.tabs.length - 1] || null;
            });
            if (!Number.isInteger(L.focused) || L.focused < 0 || L.focused >= L.panes.length) L.focused = 0;
            return L;
        }

        function focusedPane() { const L = ensureLayout(); return L.panes[L.focused]; }

        function getFocusedEditor() {
            return document.querySelector(`.note-editor[data-pane="${ensureLayout().focused}"]`);
        }

        function _syncSelected() {
            selectedNoteId = focusedPane().active || null;
        }

        /* Grava ja o que ainda esta so no editor (debounce pendente). */
        function flushNoteSaves() {
            const L = ensureLayout();
            L.panes.forEach((p, i) => {
                if (!paneSaveTimers[i]) return;
                clearTimeout(paneSaveTimers[i]);
                paneSaveTimers[i] = null;
                const ed = document.querySelector(`.note-editor[data-pane="${i}"]`);
                const note = p.active && state.notepad.find(n => n.id === p.active);
                if (ed && note) note.content = sanitizarHtml(ed.innerHTML);
            });
        }

        function renderPaneTabbars() {
            const L = ensureLayout();
            L.panes.forEach((p, i) => {
                const bar = document.querySelector(`.pane-tabbar[data-pane="${i}"]`);
                if (!bar) return;
                const tabs = p.tabs.map(id => {
                    const n = state.notepad.find(x => x.id === id);
                    if (!n) return '';
                    return `<div class="pane-tab ${id === p.active ? 'ativa' : ''}" draggable="true" title="${escapeHtml(n.title || 'Sem título')}"
                                 ondragstart="tabDragStart(event, ${i}, '${id}')" onclick="activateTab(${i}, '${id}')">
                                <i class="${n.icon || 'fa-regular fa-file-lines'} cg-keep text-[11px]" ${estiloIconeNota(n)}></i>
                                <span class="truncate">${escapeHtml(n.title || 'Sem título')}</span>
                                <button onclick="event.stopPropagation(); closeTab(${i}, '${id}')" class="text-gray-500 hover:text-white" title="Fechar aba"><i class="fa-solid fa-xmark text-[10px]"></i></button>
                            </div>`;
                }).join('');
                bar.innerHTML = `${tabs}
                    <button onclick="openPanePicker(${i}, event)" class="px-2 py-1 text-gray-500 hover:text-white rounded" title="Abrir outra nota nesta tela"><i class="fa-solid fa-plus text-xs"></i></button>
                    ${L.panes.length > 1 ? `<button onclick="closePane(${i})" class="ml-auto px-2 py-1 text-gray-500 hover:text-white rounded" title="Fechar este painel"><i class="fa-solid fa-xmark text-xs"></i></button>` : ''}`;
            });
        }

        function renderEditorPanes() {
            const host = document.getElementById('editor-panes');
            if (!host) return;
            flushNoteSaves();
            const L = ensureLayout();
            _syncSelected();
            host.innerHTML = L.panes.map((p, i) => `
                <div class="note-pane flex-1 min-w-0 flex flex-col ${i === L.focused ? 'foco' : ''}" data-pane="${i}"
                     ondragover="paneDragOver(event)" ondrop="paneDrop(event, ${i})" onmousedown="setFocusedPane(${i})">
                    <div class="pane-tabbar flex items-end gap-1 px-2 pt-1.5 bg-[#0a0a0a] border-b border-[#262626] overflow-x-auto flex-shrink-0" data-pane="${i}"></div>
                    <div class="note-editor flex-1 p-8 overflow-y-auto text-sm text-gray-200 focus:outline-none min-h-0 leading-relaxed font-sans bg-black ${p.active ? '' : 'hidden'}"
                         data-pane="${i}" contenteditable="true" oninput="onPaneInput(${i})" placeholder="Comece a digitar sua anotação no Vault aqui..."></div>
                    <div class="flex-1 flex items-center justify-center text-xs text-gray-600 ${p.active ? 'hidden' : ''}">Nenhuma nota aberta neste painel. Use + para abrir uma.</div>
                </div>`).join('');
            L.panes.forEach((p, i) => {
                const ed = host.querySelector(`.note-editor[data-pane="${i}"]`);
                const note = p.active && state.notepad.find(n => n.id === p.active);
                if (ed && note) {
                    // Sanitiza tambem na LEITURA (notas antigas ou vindas de outra maquina).
                    ed.innerHTML = sanitizarHtml(note.content || '');
                    instalarSanitizacaoDoEditor(ed);
                    hidratarQuadroDeTarefas(ed, note.id); linkificarArvore(ed, null);
                }
            });
            renderPaneTabbars();
            refreshNoteHeader();
            updateWordCount();
        }

        function refreshNoteHeader() {
            const note = selectedNoteId && state.notepad.find(n => n.id === selectedNoteId);
            const t = document.getElementById('noteTitleInput');
            if (t) t.value = note ? (note.title || '') : '';
            const btnIcon = document.getElementById('btn-current-note-icon');
            if (btnIcon) btnIcon.innerHTML = `<i class="${(note && note.icon) || 'fa-regular fa-file-lines'} text-sm" ${estiloIconeNota(note)}></i>`;
            ntResEditId = null;
            ntResRender();
        }

        function setFocusedPane(i) {
            const L = ensureLayout();
            if (L.focused === i || !L.panes[i]) return;
            L.focused = i;
            document.querySelectorAll('.note-pane').forEach(el => el.classList.toggle('foco', Number(el.dataset.pane) === i));
            _syncSelected();
            refreshNoteHeader();
            updateWordCount();
            renderNotepadTree();
            saveState(false);
        }

        function activateTab(i, noteId) {
            const L = ensureLayout();
            if (!L.panes[i]) return;
            L.focused = i;
            L.panes[i].active = noteId;
            saveState(false);
            renderEditorPanes();
            renderNotepadTree();
        }

        function closeTab(i, noteId) {
            const L = ensureLayout();
            const p = L.panes[i];
            if (!p) return;
            flushNoteSaves();
            const idx = p.tabs.indexOf(noteId);
            if (idx < 0) return;
            p.tabs.splice(idx, 1);
            if (p.active === noteId) p.active = p.tabs[Math.min(idx, p.tabs.length - 1)] || null;
            if (p.tabs.length === 0 && L.panes.length > 1) {
                L.panes.splice(i, 1);
                L.focused = Math.min(L.focused, L.panes.length - 1);
            }
            saveState(false);
            renderEditorPanes();
            renderNotepadTree();
        }

        function splitPane() {
            const L = ensureLayout();
            if (L.panes.length >= MAX_PANES) { showToast('Máximo de ' + MAX_PANES + ' painéis lado a lado.'); return; }
            flushNoteSaves();
            const atual = L.panes[L.focused];
            const nova = { tabs: atual.active ? [atual.active] : [], active: atual.active || null };
            L.panes.splice(L.focused + 1, 0, nova);
            L.focused += 1;
            saveState(false);
            renderEditorPanes();
        }

        function closePane(i) {
            const L = ensureLayout();
            if (L.panes.length <= 1 || !L.panes[i]) return;
            flushNoteSaves();
            L.panes.splice(i, 1);
            L.focused = Math.min(L.focused, L.panes.length - 1);
            saveState(false);
            renderEditorPanes();
            renderNotepadTree();
        }

        function openNoteInPane(i, noteId) {
            const L = ensureLayout();
            const p = L.panes[i];
            if (!p || !state.notepad.some(n => n.id === noteId)) return;
            flushNoteSaves();
            if (!p.tabs.includes(noteId)) p.tabs.push(noteId);
            p.active = noteId;
            L.focused = i;
            if (revelarNota(noteId)) { /* ramo aberto; salvo abaixo */ }
            saveState(false);
            renderEditorPanes();
            renderNotepadTree();
        }

        /* Seletor flutuante: lista as notas para abrir como nova aba. */
        function openPanePicker(i, event) {
            event.stopPropagation();
            closePanePicker();
            const box = document.createElement('div');
            box.id = 'pane-picker';
            box.className = 'fixed z-50 w-64 max-h-80 overflow-y-auto bg-[#0f0f0f] border border-[#262626] rounded-lg shadow-2xl p-1.5 text-xs';
            const r = event.currentTarget.getBoundingClientRect();
            box.style.left = Math.min(r.left, window.innerWidth - 270) + 'px';
            box.style.top = (r.bottom + 4) + 'px';
            box.onclick = e => e.stopPropagation();
            box.innerHTML = `<input id="pane-picker-search" type="text" placeholder="Buscar nota..." class="w-full mb-1 px-2 py-1.5 bg-white/5 border border-transparent focus:border-white/20 rounded text-xs text-gray-200 focus:outline-none">
                             <div id="pane-picker-list"></div>`;
            document.body.appendChild(box);
            const lista = box.querySelector('#pane-picker-list');
            const pintar = (q) => {
                const t = (q || '').toLowerCase();
                const itens = state.notepad.filter(n => !t || (n.title || '').toLowerCase().includes(t)).slice(0, 60);
                lista.innerHTML = `<button data-novo="1" class="w-full text-left px-2 py-1.5 rounded hover:bg-white/10 text-gray-200 flex items-center gap-2 cursor-pointer"><i class="fa-solid fa-plus text-[10px]"></i> Nova nota</button>` +
                    itens.map(n => `<button data-id="${n.id}" class="w-full text-left px-2 py-1.5 rounded hover:bg-white/10 text-gray-300 flex items-center gap-2 cursor-pointer">
                        <i class="${n.icon || 'fa-regular fa-file-lines'} cg-keep text-[11px]" ${estiloIconeNota(n)}></i><span class="truncate">${escapeHtml(n.title || 'Sem título')}</span></button>`).join('');
            };
            pintar('');
            box.querySelector('#pane-picker-search').oninput = e => pintar(e.target.value);
            box.querySelector('#pane-picker-search').focus();
            lista.onclick = e => {
                const b = e.target.closest('button');
                if (!b) return;
                closePanePicker();
                if (b.dataset.novo) { setFocusedPane(i); addRootNote(); return; }
                openNoteInPane(i, b.dataset.id);
            };
        }

        function closePanePicker() {
            const b = document.getElementById('pane-picker');
            if (b) b.remove();
        }
        document.addEventListener('click', closePanePicker);

        /* Arrastar uma aba de um painel para outro. */
        let dragTab = null;
        function tabDragStart(event, i, noteId) {
            dragTab = { de: i, id: noteId };
            event.dataTransfer.effectAllowed = 'move';
            try { event.dataTransfer.setData('text/plain', noteId); } catch (e) {}
        }
        function paneDragOver(event) {
            if (dragTab) event.preventDefault();
        }
        function paneDrop(event, para) {
            if (!dragTab) return;
            event.preventDefault();
            const { de, id } = dragTab;
            dragTab = null;
            if (de === para) return;
            const L = ensureLayout();
            const origem = L.panes[de], destino = L.panes[para];
            if (!origem || !destino) return;
            flushNoteSaves();
            origem.tabs = origem.tabs.filter(t => t !== id);
            if (origem.active === id) origem.active = origem.tabs[origem.tabs.length - 1] || null;
            if (!destino.tabs.includes(id)) destino.tabs.push(id);
            destino.active = id;
            L.focused = para;
            if (origem.tabs.length === 0 && L.panes.length > 1) {
                L.panes.splice(de, 1);
                L.focused = L.panes.indexOf(destino);
            }
            saveState(false);
            renderEditorPanes();
            renderNotepadTree();
        }

        function onPaneInput(i) {
            setFocusedPane(i);
            updateWordCount();
            if (paneSaveTimers[i]) clearTimeout(paneSaveTimers[i]);
            paneSaveTimers[i] = setTimeout(() => {
                paneSaveTimers[i] = null;
                const p = ensureLayout().panes[i];
                const ed = document.querySelector(`.note-editor[data-pane="${i}"]`);
                const note = p && p.active && state.notepad.find(n => n.id === p.active);
                if (!ed || !note) return;
                note.content = sanitizarHtml(ed.innerHTML);
                saveState(false);
                // Mesma nota aberta em outro painel: mantem os dois iguais.
                ensureLayout().panes.forEach((q, j) => {
                    if (j === i || q.active !== note.id) return;
                    const outro = document.querySelector(`.note-editor[data-pane="${j}"]`);
                    if (outro && document.activeElement !== outro) { outro.innerHTML = sanitizarHtml(note.content); hidratarQuadroDeTarefas(outro, note.id); }
                });
            }, 800);
        }

        function selectNote(noteId) {
            const note = state.notepad.find(n => n.id === noteId);
            if (!note) return;
            const L = ensureLayout();
            flushNoteSaves();
            // Ja aberta num painel? So foca. Senao entra como aba no painel em foco.
            let alvo = L.panes.findIndex(p => p.tabs.includes(noteId));
            if (alvo < 0 || (alvo !== L.focused && L.panes[L.focused].tabs.length === 0)) alvo = L.focused;
            const p = L.panes[alvo];
            if (!p.tabs.includes(noteId)) p.tabs.push(noteId);
            p.active = noteId;
            L.focused = alvo;
            // Se a nota estiver dentro de um ramo recolhido, abre o caminho ate ela.
            revelarNota(noteId);
            saveState(false);
            renderEditorPanes();
            renderNotepadTree();
        }

        function addRootNote() {
            const newNote = {
                id: 'note-' + Date.now(),
                parentId: null,
                title: 'Nova Nota',
                icon: 'fa-regular fa-file-lines',
                content: '<p></p>',
                expanded: true,
                createdAt: new Date().toISOString()
            };
            state.notepad.push(newNote);
            // Sem isso, criar uma subnota num ramo recolhido não mostraria nada.
            const pai = state.notepad.find(n => n.id === parentId);
            if (pai) pai.expanded = true;
            saveState(true, true);
            renderNotepadTree();
            selectNote(newNote.id);
        }

        function addChildNote(parentId) {
            const newNote = {
                id: 'note-' + Date.now(),
                parentId: parentId || null,
                title: 'Nova Subnota',
                icon: 'fa-regular fa-file-lines',
                content: '<p></p>',
                expanded: true,
                createdAt: new Date().toISOString()
            };
            state.notepad.push(newNote);
            saveState(true, true);
            renderNotepadTree();
            selectNote(newNote.id);
        }

        function deleteCurrentNote() {
            if (!selectedNoteId) return;
            const apagar = selectedNoteId;
            state.notepad = state.notepad.filter(n => n.id !== apagar && n.parentId !== apagar);
            const L = ensureLayout();
            if (!focusedPane().active && state.notepad.length > 0) {
                const p = focusedPane();
                p.tabs.push(state.notepad[0].id);
                p.active = state.notepad[0].id;
            }
            saveState(true, true);
            renderEditorPanes();
            renderNotepadTree();
        }

        let debounceNoteTitle = null;
        function saveNoteTitleLive() {
            if (debounceNoteTitle) clearTimeout(debounceNoteTitle);
            debounceNoteTitle = setTimeout(() => {
                if (!selectedNoteId) return;
                const note = state.notepad.find(n => n.id === selectedNoteId);
                if (note) {
                    note.title = document.getElementById('noteTitleInput').value;
                    saveState(false);
                    renderNotepadTree();
                    renderPaneTabbars();
                }
            }, 500);
        }

        function saveNoteContentLive() {
            // Mantido por compatibilidade: dispara o salvamento do painel em foco.
            onPaneInput(ensureLayout().focused);
        }

        /* ---------------- Links no texto da Vault ---------------- */
        const RE_URL_AUTO = /(?:https?:\/\/|www\.)[^\s<>"']*[^\s<>"'.,;:!?)\]}]/gi;
        let _linkRange = null;

        function _urlNormalizada(v) {
            let u = String(v || '').trim();
            if (!u) return '';
            if (!/^[a-z][a-z0-9+.-]*:/i.test(u)) u = 'https://' + u;
            return /^(https?:|mailto:)/i.test(u) ? u : null;
        }

        /* Troca URLs soltas de um no de texto por <a>. Devolve onde o cursor deve ficar. */
        function _linkificarNo(tn, offset) {
            const txt = tn.nodeValue;
            RE_URL_AUTO.lastIndex = 0;
            let m, ult = 0, achou = false, caret = null;
            const frag = document.createDocumentFragment();
            const add = (no, tam) => {
                if (offset != null && caret === null && offset >= ult && offset <= ult + tam) {
                    caret = { no: no.nodeType === 3 ? no : no.firstChild, off: offset - ult };
                }
                frag.appendChild(no);
            };
            while ((m = RE_URL_AUTO.exec(txt))) {
                achou = true;
                if (m.index > ult) { const p = txt.slice(ult, m.index); add(document.createTextNode(p), p.length); ult = m.index; }
                const a = document.createElement('a');
                a.href = /^www\./i.test(m[0]) ? 'https://' + m[0] : m[0];
                a.textContent = m[0];
                add(a, m[0].length); ult = m.index + m[0].length;
            }
            if (!achou) return null;
            if (ult < txt.length) { const p = txt.slice(ult); add(document.createTextNode(p), p.length); }
            tn.parentNode.replaceChild(frag, tn);
            return caret || true;
        }

        function _textoLinkificavel(tn) {
            const p = tn.parentElement;
            return !!p && !p.closest('a, pre, code, .nx-taskblock, [contenteditable="false"]');
        }

        function linkificarArvore(raiz, pular) {
            const nos = [];
            const w = document.createTreeWalker(raiz, NodeFilter.SHOW_TEXT, null, false);
            let n;
            while ((n = w.nextNode())) if (n !== pular && _textoLinkificavel(n)) nos.push(n);
            let mudou = false;
            nos.forEach(t => { RE_URL_AUTO.lastIndex = 0; if (RE_URL_AUTO.test(t.nodeValue) && _linkificarNo(t, null)) mudou = true; });
            return mudou;
        }

        function linkificarNoCursor(ed) {
            const sel = window.getSelection();
            if (!sel || !sel.rangeCount || !sel.isCollapsed) return false;
            const tn = sel.anchorNode;
            if (!tn || tn.nodeType !== 3 || !ed.contains(tn) || !_textoLinkificavel(tn)) return false;
            const r = _linkificarNo(tn, sel.anchorOffset);
            if (!r) return false;
            if (r !== true && r.no) {
                const nr = document.createRange();
                nr.setStart(r.no, Math.min(r.off, r.no.nodeValue.length)); nr.collapse(true);
                sel.removeAllRanges(); sel.addRange(nr);
            }
            return true;
        }

        function abrirLinkModal() {
            const ed = getFocusedEditor();
            if (!ed) { showToast('Abra uma nota do Vault primeiro.'); return; }
            const sel = window.getSelection();
            _linkRange = (sel && sel.rangeCount && ed.contains(sel.anchorNode)) ? sel.getRangeAt(0).cloneRange() : null;
            if (!_linkRange) { showToast('Clique no texto da nota primeiro.'); return; }
            const no = _linkRange.commonAncestorContainer;
            const a = (no.nodeType === 1 ? no : no.parentElement).closest('a');
            document.getElementById('linkUrlInput').value = a ? (a.getAttribute('href') || '') : '';
            const m = document.getElementById('linkModal');
            m.classList.remove('hidden'); m.classList.add('flex');
            setTimeout(() => { const i = document.getElementById('linkUrlInput'); i.focus(); i.select(); }, 30);
        }
        function fecharLinkModal() {
            const m = document.getElementById('linkModal');
            if (m) { m.classList.add('hidden'); m.classList.remove('flex'); }
        }
        function confirmarLink() {
            const ed = getFocusedEditor();
            const bruto = document.getElementById('linkUrlInput').value;
            const url = _urlNormalizada(bruto);
            if (url === null) { showToast('Use um link http(s):// ou mailto:.'); return; }
            fecharLinkModal();
            if (!ed || !_linkRange) return;
            ed.focus();
            const sel = window.getSelection();
            sel.removeAllRanges(); sel.addRange(_linkRange);
            if (!url) document.execCommand('unlink');
            else if (sel.isCollapsed) {
                const no = sel.anchorNode;
                const a = (no.nodeType === 1 ? no : no.parentElement).closest('a');
                if (a) a.setAttribute('href', url);
                else document.execCommand('insertHTML', false, `<a href="${escapeHtml(url)}">${escapeHtml(bruto.trim())}</a>&nbsp;`);
            } else document.execCommand('createLink', false, url);
            _linkRange = null;
            saveNoteContentLive();
        }
        document.addEventListener('keydown', e => {
            const m = document.getElementById('linkModal');
            if (m && !m.classList.contains('hidden')) {
                if (e.key === 'Enter') { e.preventDefault(); confirmarLink(); }
                else if (e.key === 'Escape') fecharLinkModal();
            } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k' && e.target.closest && e.target.closest('.note-editor')) {
                e.preventDefault(); abrirLinkModal();
            }
        });

        function limparFormatacao() {
            // removeFormat sozinho nao desfaz titulos (H1/H2): eles sao blocos,
            // nao formatacao inline. Volta o bloco para paragrafo tambem.
            const ed = getFocusedEditor();
            if (!ed) return;
            ed.focus();
            document.execCommand('removeFormat', false, null);
            document.execCommand('formatBlock', false, '<p>');
            saveNoteContentLive();
        }

        function formatDoc(cmd, val = null) {
            const ed = getFocusedEditor();
            if (!ed) return;
            document.execCommand(cmd, false, val);
            ed.focus();
            saveNoteContentLive();
        }

        function updateWordCount() {
            const ed = getFocusedEditor();
            const text = (ed && ed.innerText) || '';
            const words = text.trim() ? text.trim().split(/\s+/).length : 0;
            const chars = text.length;
            document.getElementById('note-word-count').innerText = `${words} palavras • ${chars} caracteres`;
        }

        function openNoteIconModal() {
            if (!selectedNoteId) return;
            openNoteIconModalFor(selectedNoteId);
        }

        function openNoteIconModalFor(noteId) {
            selectedNoteId = noteId;
            const note = state.notepad.find(n => n.id === noteId);
            tempNoteIcon = note?.icon || 'fa-regular fa-file-lines';
            tempNoteColor = (note && note.iconColor) || '';

            renderIconPicker('noteIconPickerContainer', tempNoteIcon, (iconClass) => {
                tempNoteIcon = iconClass;
            });
            renderNoteColorPicker();

            document.getElementById('noteIconModal').classList.remove('hidden');
        }

        let tempNoteColor = '';
        function renderNoteColorPicker() {
            const c = document.getElementById('noteIconColorPicker');
            if (!c) return;
            c.innerHTML = NOTE_ICON_CORES.map(k => `
                <button type="button" title="${k.nome}" onclick="tempNoteColor='${k.hex}'; renderNoteColorPicker()"
                        class="nx-corbtn ${tempNoteColor === k.hex ? 'on' : ''}" style="background:${k.hex}"></button>`).join('') +
                `<button type="button" title="Padrão" onclick="tempNoteColor=''; renderNoteColorPicker()" class="nx-corbtn ${tempNoteColor === '' ? 'on' : ''} text-[9px] text-gray-400 flex items-center justify-center" style="background:transparent">A</button>`;
        }

        function closeNoteIconModal() {
            document.getElementById('noteIconModal').classList.add('hidden');
        }

        function saveNoteIconModal() {
            if (!selectedNoteId) return;
            const note = state.notepad.find(n => n.id === selectedNoteId);
            if (note) {
                note.icon = tempNoteIcon;
                if (tempNoteColor) note.iconColor = tempNoteColor; else delete note.iconColor;
                saveState(true, true);
                selectNote(selectedNoteId);
            }
            closeNoteIconModal();
            showToast("Ícone da nota atualizado!");
        }

        function renderBadges() {
            const todayStr = new Date().toISOString().split('T')[0];
            document.getElementById('badge-myday').innerText = state.tasks.filter(t => (t.isMyDay === false ? false : (t.isMyDay === true || t.dueDate === todayStr)) && (Number(t.progress) || 0) < 100).length;
            document.getElementById('badge-planned').innerText = state.tasks.filter(t => t.dueDate && (Number(t.progress) || 0) < 100).length;
            document.getElementById('badge-all').innerText = state.tasks.filter(t => (Number(t.progress) || 0) < 100).length;
        }

        function debouncedRenderTasksList() { renderTasksList(); }

        function toggleCompletedTasks() {
            document.getElementById('completed-tasks-list').classList.toggle('hidden');
            document.getElementById('completed-chevron').classList.toggle('-rotate-90');
        }

        function renderKanbanView() {
            const list = getFilteredTasks();
            const colTodo = document.getElementById('kanban-col-todo');
            const colProg = document.getElementById('kanban-col-progress');
            const colRev = document.getElementById('kanban-col-review');
            const colDone = document.getElementById('kanban-col-done');

            const todo = list.filter(t => (Number(t.progress) || 0) === 0);
            const prog = list.filter(t => (Number(t.progress) || 0) > 0 && (Number(t.progress) || 0) < 75);
            const rev = list.filter(t => (Number(t.progress) || 0) >= 75 && (Number(t.progress) || 0) < 100);
            const done = list.filter(t => (Number(t.progress) || 0) >= 100);

            document.getElementById('kanban-count-todo').innerText = todo.length;
            document.getElementById('kanban-count-progress').innerText = prog.length;
            document.getElementById('kanban-count-review').innerText = rev.length;
            document.getElementById('kanban-count-done').innerText = done.length;

            colTodo.innerHTML = todo.map(t => createKanbanCardHTML(t)).join('');
            colProg.innerHTML = prog.map(t => createKanbanCardHTML(t)).join('');
            colRev.innerHTML = rev.map(t => createKanbanCardHTML(t)).join('');
            colDone.innerHTML = done.map(t => createKanbanCardHTML(t)).join('');
        }


        function openCategoryModal(catId = null) {
            document.getElementById('editingCategoryId').value = catId || '';
            const titleEl = document.getElementById('categoryModalTitle');
            const delBtn = document.getElementById('deleteCatBtn');
            const inputEl = document.getElementById('newCategoryName');
            
            if (catId) {
                const c = state.categories.find(x => x.id === catId);
                titleEl.innerText = 'Editar Categoria';
                inputEl.value = c?.name || '';
                selectedCategoryIcon = c?.icon || 'fa-regular fa-folder';
                delBtn.classList.remove('hidden');
            } else {
                titleEl.innerText = 'Nova Categoria';
                inputEl.value = '';
                selectedCategoryIcon = 'fa-regular fa-folder';
                delBtn.classList.add('hidden');
            }

            renderIconPicker('categoryIconPicker', selectedCategoryIcon, (iconClass) => {
                selectedCategoryIcon = iconClass;
            });

            document.getElementById('categoryModal').classList.remove('hidden');
        }

        function closeCategoryModal() { document.getElementById('categoryModal').classList.add('hidden'); }

        function saveCategoryModal() {
            const catId = document.getElementById('editingCategoryId').value;
            const name = document.getElementById('newCategoryName').value.trim();
            if (!name) return;

            if (catId) {
                const c = state.categories.find(x => x.id === catId);
                if (c) {
                    c.name = name;
                    c.icon = selectedCategoryIcon;
                }
            } else {
                state.categories.push({ id: 'cat-' + Date.now(), name: name, icon: selectedCategoryIcon });
            }

            saveState(true, true);
            renderSidebarCategories();
            closeCategoryModal();
            showToast(catId ? "Categoria salva!" : "Categoria criada!");
        }

        function deleteCurrentEditingCategory() {
            const catId = document.getElementById('editingCategoryId').value;
            if (!catId) return;
            state.categories = state.categories.filter(c => c.id !== catId);
            state.tasks.forEach(t => { if (t.categoryId === catId) t.categoryId = null; });
            saveState(true, true);
            renderSidebarCategories();
            closeCategoryModal();
            renderAll();
            showToast("Categoria excluída.");
        }

        function openProjectModal(projId = null) {
            document.getElementById('editingProjectId').value = projId || '';
            const titleEl = document.getElementById('projectModalTitle');
            const delBtn = document.getElementById('deleteProjBtn');
            const inputEl = document.getElementById('newProjectName');
            
            if (projId) {
                const p = state.projects.find(x => x.id === projId);
                titleEl.innerText = 'Editar Projeto';
                inputEl.value = p?.name || '';
                selectedProjectIcon = p?.icon || 'fa-solid fa-folder-tree';
                delBtn.classList.remove('hidden');
            } else {
                titleEl.innerText = 'Novo Projeto';
                inputEl.value = '';
                selectedProjectIcon = 'fa-solid fa-folder-tree';
                delBtn.classList.add('hidden');
            }

            renderIconPicker('projectIconPicker', selectedProjectIcon, (iconClass) => {
                selectedProjectIcon = iconClass;
            });

            document.getElementById('projectModal').classList.remove('hidden');
        }

        function closeProjectModal() { document.getElementById('projectModal').classList.add('hidden'); }

        function saveProjectModal() {
            const projId = document.getElementById('editingProjectId').value;
            const name = document.getElementById('newProjectName').value.trim();
            if (!name) return;

            if (projId) {
                const p = state.projects.find(x => x.id === projId);
                if (p) {
                    p.name = name;
                    p.icon = selectedProjectIcon;
                }
            } else {
                state.projects.push({ id: 'proj-' + Date.now(), name: name, icon: selectedProjectIcon, color: '#4272c4' });
            }

            saveState(true, true);
            renderSidebarProjects();
            closeProjectModal();
            showToast(projId ? "Projeto salvo!" : "Projeto criado!");
        }

        function deleteCurrentEditingProject() {
            const projId = document.getElementById('editingProjectId').value;
            if (!projId) return;
            state.projects = state.projects.filter(p => p.id !== projId);
            state.tasks.forEach(t => { if (t.projectId === projId) t.projectId = null; });
            saveState(true, true);
            renderSidebarProjects();
            closeProjectModal();
            renderAll();
            showToast("Projeto excluído.");
        }

        function renderIconPicker(containerId, currentSelectedIcon, onSelect) {
            const container = document.getElementById(containerId);
            if (!container) return;
            container.innerHTML = AVAILABLE_ICONS.map(ic => `
                <button onclick="event.preventDefault(); selectIconInPicker('${containerId}', '${ic}')" class="p-2 text-center rounded border transition cursor-pointer ${ic === currentSelectedIcon ? 'border-[#4272c4] bg-[#4272c4]/20 text-white' : 'border-white/10 text-gray-400 hover:text-white hover:bg-white/5'}">
                    <i class="${ic} text-xs"></i>
                </button>
            `).join('');

            container.dataset.selectedIcon = currentSelectedIcon;
        }

        function selectIconInPicker(containerId, iconClass) {
            const container = document.getElementById(containerId);
            if (!container) return;
            if (containerId === 'categoryIconPicker') selectedCategoryIcon = iconClass;
            if (containerId === 'projectIconPicker') selectedProjectIcon = iconClass;
            if (containerId === 'noteIconPickerContainer') tempNoteIcon = iconClass;
            renderIconPicker(containerId, iconClass);
        }

        function showToast(msg) {
            const container = document.getElementById('toastContainer');
            const toast = document.createElement('div');
            toast.className = 'px-3.5 py-2 bg-[#0a0a0a] border border-[#262626] shadow-2xl text-white rounded text-xs font-semibold flex items-center gap-2 transition-all duration-200';
            const icon = document.createElement('i');
            icon.className = 'fa-solid fa-circle-check text-[#4272c4]';
            toast.append(icon, String(msg));
            container.appendChild(toast);
            setTimeout(() => toast.remove(), 2600);
        }

        function formatDateBR(dateStr) {
            if (!dateStr) return '';
            const p = dateStr.split('-');
            return p.length === 3 ? `${p[2]}/${p[1]}/${p[0]}` : dateStr;
        }

        /* ==================================================================
           CENTRAL DE NOTIFICAÇÕES & MONITORAMENTO DE PRAZOS (DEADLINE ENGINE)
           ================================================================== */
        let notifiedTaskIds = new Set();
        let lastNotifCheckDate = null;

        function getTodayDateStr() {
            const d = new Date();
            const year = d.getFullYear();
            const month = String(d.getMonth() + 1).padStart(2, '0');
            const day = String(d.getDate()).padStart(2, '0');
            return `${year}-${month}-${day}`;
        }

        function calculateDaysDiff(dateStr1, dateStr2) {
            try {
                const [y1, m1, d1] = dateStr1.split('-').map(Number);
                const [y2, m2, d2] = dateStr2.split('-').map(Number);
                const dt1 = new Date(y1, m1 - 1, d1);
                const dt2 = new Date(y2, m2 - 1, d2);
                const diffTime = dt1.getTime() - dt2.getTime();
                return Math.round(diffTime / (1000 * 60 * 60 * 24));
            } catch (e) {
                return 0;
            }
        }

        function getDeadlineStatus(t, todayStr) {
            if (!t.dueDate) return null;
            const diff = calculateDaysDiff(t.dueDate, todayStr);
            if (diff < 0) {
                return { type: 'overdue', diff: Math.abs(diff), label: `Atrasada (${Math.abs(diff)}d)` };
            } else if (diff === 0) {
                return { type: 'today', diff: 0, label: 'Vence Hoje' };
            } else if (diff === 1) {
                return { type: 'tomorrow', diff: 1, label: 'Vence Amanhã' };
            } else if (diff <= 3) {
                return { type: 'soon', diff: diff, label: `Vence em ${diff}d` };
            }
            return null;
        }

        function checkDeadlinesAndNotify(forceNotify = false) {
            if (!state || !Array.isArray(state.tasks)) return;

            const today = getTodayDateStr();
            if (lastNotifCheckDate && lastNotifCheckDate !== today) {
                notifiedTaskIds.clear();
            }
            lastNotifCheckDate = today;

            const pendingTasks = state.tasks.filter(t => (Number(t.progress) || 0) < 100 && !t.completed);
            
            const overdueTasks = [];
            const todayTasks = [];
            const soonTasks = [];

            pendingTasks.forEach(t => {
                const status = getDeadlineStatus(t, today);
                if (!status) return;
                const item = { task: t, status };
                if (status.type === 'overdue') overdueTasks.push(item);
                else if (status.type === 'today') todayTasks.push(item);
                else soonTasks.push(item);
            });

            overdueTasks.sort((a, b) => a.task.dueDate.localeCompare(b.task.dueDate));
            todayTasks.sort((a, b) => (b.task.priority === 'Urgente' ? 1 : 0) - (a.task.priority === 'Urgente' ? 1 : 0));
            soonTasks.sort((a, b) => a.task.dueDate.localeCompare(b.task.dueDate));

            const totalCritical = overdueTasks.length + todayTasks.length;
            const totalAlerts = totalCritical + soonTasks.length;

            // 1. Atualizar Badge no Header (Sino)
            const badgeCount = document.getElementById('notifBadgeCount');
            const bellIcon = document.getElementById('notifBellIcon');
            const totalBadge = document.getElementById('notifTotalBadge');
            
            if (badgeCount) {
                if (totalAlerts > 0) {
                    badgeCount.innerText = totalAlerts > 99 ? '99+' : totalAlerts;
                    badgeCount.classList.remove('hidden');
                    if (totalCritical > 0) {
                        badgeCount.className = "absolute -top-1.5 -right-1.5 px-1.5 py-0.2 bg-rose-600 text-white font-bold text-[9px] rounded-full border border-[#0a0a0a] shadow-sm animate-pulse";
                        if (bellIcon) bellIcon.className = "fa-solid fa-bell text-rose-400 text-xs";
                    } else {
                        badgeCount.className = "absolute -top-1.5 -right-1.5 px-1.5 py-0.2 bg-amber-500 text-white font-bold text-[9px] rounded-full border border-[#0a0a0a] shadow-sm";
                        if (bellIcon) bellIcon.className = "fa-solid fa-bell text-amber-400 text-xs";
                    }
                } else {
                    badgeCount.classList.add('hidden');
                    if (bellIcon) bellIcon.className = "fa-regular fa-bell text-gray-400 text-xs";
                }
            }

            if (totalBadge) {
                totalBadge.innerText = String(totalAlerts);
            }

            // 2. Renderizar lista dentro do painel
            renderNotificationPanelContent(overdueTasks, todayTasks, soonTasks);

            // 3. Atualizar Badge na Barra de Tarefas do Windows
            if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.update_taskbar_badge === 'function') {
                try {
                    const desc = totalCritical > 0
                        ? `NEXUS - ${totalCritical} tarefa(s) com prazo crítico!`
                        : (totalAlerts > 0 ? `NEXUS - ${totalAlerts} tarefa(s) próximas` : "");
                    window.pywebview.api.update_taskbar_badge(totalCritical > 0 ? totalCritical : (totalAlerts > 0 ? totalAlerts : 0), desc);
                } catch (e) {
                    console.error("Erro ao atualizar taskbar badge:", e);
                }
            }

            // 4. Disparar Notificação Desktop do Windows (Toast)
            if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.send_desktop_notification === 'function') {
                const tasksToNotify = [];
                
                todayTasks.forEach(item => {
                    if (forceNotify || !notifiedTaskIds.has(item.task.id)) {
                        tasksToNotify.push({ task: item.task, type: 'today', diff: 0 });
                        notifiedTaskIds.add(item.task.id);
                    }
                });

                overdueTasks.slice(0, 2).forEach(item => {
                    if (forceNotify || !notifiedTaskIds.has(item.task.id)) {
                        tasksToNotify.push({ task: item.task, type: 'overdue', diff: item.status.diff });
                        notifiedTaskIds.add(item.task.id);
                    }
                });

                if (tasksToNotify.length > 0) {
                    // Direto ao ponto: o Windows ja assina o aviso como NEXUS.
                    const curto = v => { v = String(v || '').trim(); return v.length > 60 ? v.slice(0, 57) + '…' : v; };
                    if (tasksToNotify.length === 1) {
                        const n = tasksToNotify[0];
                        window.pywebview.api.send_desktop_notification(curto(n.task.title), n.type === 'today' ? 'Vence hoje' : nxTextoAtraso(n.diff), true);
                    } else {
                        const nA = tasksToNotify.filter(n => n.type === 'overdue').length, nH = tasksToNotify.length - nA;
                        const titulo = [nA ? `${nA} atrasada${nA > 1 ? 's' : ''}` : '', nH ? `${nH} vence${nH > 1 ? 'm' : ''} hoje` : ''].filter(Boolean).join(' · ');
                        const linhas = tasksToNotify.slice(0, 3).map(n => '• ' + curto(n.task.title));
                        if (tasksToNotify.length > 3) linhas.push(`+ ${tasksToNotify.length - 3} outras`);
                        window.pywebview.api.send_desktop_notification(titulo, linhas.join('\n'), true);
                    }
                }
            }
        }

        function nxTextoAtraso(d) { d = Math.max(1, Number(d) || 1); return d === 1 ? 'Atrasada há 1 dia' : `Atrasada há ${d} dias`; }
        function renderNotificationPanelContent(overdueTasks, todayTasks, soonTasks) {
            const box = document.getElementById('notificationList');
            if (!box) return;
            const itens = overdueTasks.map(i => ['atr', 'fa-solid fa-circle-exclamation', nxTextoAtraso(i.status.diff), i.task])
                .concat(todayTasks.map(i => ['hoje', 'fa-solid fa-clock', 'Vence hoje', i.task]))
                .concat(soonTasks.map(i => ['prox', 'fa-regular fa-calendar', i.status.diff === 1 ? 'Amanhã' : `Em ${i.status.diff} dias`, i.task]));
            if (!itens.length) {
                box.innerHTML = '<div class="nx-notif-empty"><i class="fa-regular fa-circle-check"></i><b>Tudo em dia</b><span>Nenhuma tarefa atrasada ou com prazo próximo.</span></div>';
                return;
            }
            box.innerHTML = itens.map(([cls, ic, txt, t]) => {
                const pj = t.projectId && state.projects.find(p => p.id === t.projectId);
                return `<div class="nx-ni ${cls}" onclick="openTaskFromNotif('${escapeJsStr(t.id)}')" title="${escapeHtml(t.title)}">
                    <i class="ic ${ic}"></i>
                    <div class="tx"><div class="tt">${escapeHtml(t.title)}</div><div class="st">${txt}${pj ? ' · ' + escapeHtml(pj.name) : ''}</div></div>
                    <button class="ck" onclick="event.stopPropagation(); quickCompleteFromNotif('${escapeJsStr(t.id)}')" title="Concluir tarefa"><i class="fa-solid fa-check"></i></button>
                </div>`;
            }).join('');
        }

        /* Popup de visualizacao rapida: so mostra os campos preenchidos */
        function openTaskPeek(id) {
            const t = state.tasks.find(x => x.id === id);
            if (!t) return;
            const cat = t.categoryId && state.categories.find(c => c.id === t.categoryId);
            const proj = t.projectId && state.projects.find(p => p.id === t.projectId);
            const prog = Number(t.progress) || 0;
            const steps = Array.isArray(t.steps) ? t.steps : [];
            const anexos = Array.isArray(t.attachments) ? t.attachments : [];
            const campo = (ic, rot, val) => `<div class="flex items-start gap-2"><i class="${ic} w-4 text-center text-gray-500 mt-0.5"></i><div class="min-w-0"><div class="text-[10px] uppercase tracking-wider text-gray-500">${rot}</div><div class="text-gray-200 break-words">${val}</div></div></div>`;
            const partes = [];
            if (cat) partes.push(campo('fa-solid fa-folder', 'Categoria', escapeHtml(cat.name)));
            if (proj) partes.push(campo('fa-solid fa-diagram-project', 'Projeto', escapeHtml(proj.name)));
            if (t.priority) partes.push(campo('fa-solid fa-flag', 'Prioridade', escapeHtml(t.priority)));
            if (t.dueDate) partes.push(campo('fa-regular fa-calendar', 'Data limite', formatDateBR(t.dueDate)));
            if (prog > 0) partes.push(campo('fa-solid fa-chart-simple', 'Progresso', `<div class="h-1.5 bg-white/10 rounded mt-1 w-40"><div class="h-full bg-[#4272c4] rounded" style="width:${Math.min(prog, 100)}%"></div></div><span class="font-mono text-[11px]">${prog}%</span>`));
            if (t.isMyDay === true) partes.push(campo('fa-solid fa-sun', 'Meu Dia', 'Sim'));
            if (t.isStarred) partes.push(campo('fa-solid fa-star', 'Importante', 'Sim'));
            if (t.notes && String(t.notes).trim()) partes.push(campo('fa-regular fa-note-sticky', 'Notas', escapeHtml(String(t.notes).trim()).replace(/\n/g, '<br>')));
            if (steps.length) partes.push(campo('fa-solid fa-list-check', `Etapas (${steps.filter(x => x.completed).length}/${steps.length})`,
                steps.map(x => `<div class="${x.completed ? 'line-through text-gray-500' : ''}">${x.completed ? '&#10003;' : '&#9675;'} ${escapeHtml(x.title || '')}</div>`).join('')));
            if (anexos.length) partes.push(campo('fa-solid fa-paperclip', 'Anexos', anexos.map(a => `<div>${escapeHtml(a.name || '')}</div>`).join('')));
            if (t.recurrence) partes.push(campo('fa-solid fa-rotate', 'Repete', escapeHtml(textoRecorrencia(t.recurrence))));
            const citada = state.notepad.filter(n => String(n.content || '').includes('#nx-task:' + t.id));
            if (citada.length) partes.push(campo('fa-solid fa-at', 'Citada nas páginas', citada.map(n =>
                `<div><a class="text-sky-400 cursor-pointer hover:underline" onclick="closeTaskPeek(); nxAbrirPaginaCitada('${escapeJsStr(n.id)}')">${escapeHtml(n.title || 'Sem título')}</a></div>`).join('')));
            if (t.createdAt) partes.push(campo('fa-regular fa-clock', 'Criada em', formatDateBR(String(t.createdAt).split('T')[0])));
            document.getElementById('taskPeekTitle').textContent = t.title || '';
            document.getElementById('taskPeekBody').innerHTML = partes.join('');
            document.getElementById('taskPeekOpen').onclick = () => { closeTaskPeek(); openTaskFromNotif(id); };
            const m = document.getElementById('taskPeekModal');
            m.classList.remove('hidden'); m.classList.add('flex');
        }
        function closeTaskPeek() {
            const m = document.getElementById('taskPeekModal');
            if (m) { m.classList.add('hidden'); m.classList.remove('flex'); }
        }
        document.addEventListener('keydown', e => { if (e.key === 'Escape') closeTaskPeek(); });

        function abrirNotificacoesModal() {
            const m = document.getElementById('notifModal');
            if (!m) return;
            if (!m.classList.contains('hidden')) { fecharNotificacoesModal(); return; }
            checkDeadlinesAndNotify(false);
            const b = document.getElementById('notifBellBtn');
            if (b) {
                const r = b.getBoundingClientRect();
                m.style.top = (r.bottom + 8) + 'px';
                m.style.right = Math.max(8, window.innerWidth - r.right - 4) + 'px';
            }
            m.classList.remove('hidden');
            m.style.animation = 'none'; void m.offsetWidth; m.style.animation = '';
        }

        function fecharNotificacoesModal() {
            const m = document.getElementById('notifModal');
            if (m) m.classList.add('hidden');
        }
        document.addEventListener('mousedown', e => {
            const m = document.getElementById('notifModal');
            if (m && !m.classList.contains('hidden') && !m.contains(e.target) && !(e.target.closest && e.target.closest('#notifBellBtn'))) fecharNotificacoesModal();
        });
        document.addEventListener('keydown', e => { if (e.key === 'Escape') fecharNotificacoesModal(); });

        function openTaskFromNotif(taskId) {
            fecharNotificacoesModal();
            if (appMode !== 'tasks') {
                switchAppMode('tasks');
            }
            openTaskDetailDrawer(taskId);
        }

        function quickCompleteFromNotif(taskId) {
            toggleTaskCompletion(taskId);
            setTimeout(() => checkDeadlinesAndNotify(false), 520);   // espera a animacao de conclusao
            showToast("Tarefa concluída!");
        }

        function testarNotificacaoWindows() {
            if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.send_desktop_notification === 'function') {
                window.pywebview.api.send_desktop_notification(
                    "Notificações ativas",
                    "Os avisos de prazo vão aparecer assim.",
                    true
                );
                showToast("Notificação de teste enviada ao Windows!");
            } else {
                showToast("Ponte com o sistema operacional não conectada.");
            }
        }

        /* ==================================================================
           TECLADO: Enter confirma, Esc cancela
           ------------------------------------------------------------------
           Um único handler global cobre todas as telas de criação/edição, em
           vez de espalhar onkeydown por cada input. Quem tem várias linhas
           (textarea, editor de notas) fica de fora: ali Enter é quebra de linha.
           ================================================================== */
        const MODAIS_COM_CONFIRMACAO = [
            { id: 'categoryModal', confirmar: () => saveCategoryModal(), cancelar: () => closeCategoryModal() },
            { id: 'projectModal',  confirmar: () => saveProjectModal(),  cancelar: () => closeProjectModal()  },
            { id: 'profileModal',  confirmar: () => saveProfile(),       cancelar: () => closeProfileModal()  },
            { id: 'noteIconModal', confirmar: null,                      cancelar: () => closeNoteIconModal() },
            { id: 'updateModal',   confirmar: null,                      cancelar: () => fecharUpdateModal()  },
            { id: 'notifModal',    confirmar: null,                      cancelar: () => fecharNotificacoesModal() },
        ];

        function modalAbertoNoTopo() {
            // O último da lista que estiver visível é o que está por cima.
            for (let i = MODAIS_COM_CONFIRMACAO.length - 1; i >= 0; i--) {
                const m = MODAIS_COM_CONFIRMACAO[i];
                const el = document.getElementById(m.id);
                if (el && !el.classList.contains('hidden')) return m;
            }
            return null;
        }

        function aceitaQuebraDeLinha(el) {
            if (!el) return false;
            const tag = (el.tagName || '').toLowerCase();
            return tag === 'textarea' || el.isContentEditable === true;
        }

        document.addEventListener('keydown', (e) => {
            const alvo = e.target;

            if (e.key === 'Escape') {
                if (taskDetailPopover.matches(':popover-open')) {
                    e.preventDefault(); closeTaskDetailDrawer(); return;
                }
                const notifPanel = document.getElementById('notificationPanel');
                if (notifPanel && (notifPanel.style.display === 'flex' || !notifPanel.classList.contains('hidden'))) {
                    e.preventDefault();
                    toggleNotificationPanel(null, false);
                    return;
                }
                const modal = modalAbertoNoTopo();
                if (modal) { e.preventDefault(); modal.cancelar(); return; }
                if (selectedTaskId) { e.preventDefault(); closeTaskDetailDrawer(); }
                return;
            }

            if (e.key !== 'Enter' || e.shiftKey || e.isComposing) return;
            if (aceitaQuebraDeLinha(alvo)) return;      // notas, editor do Vault

            // 0) Tela de entrada aberta: Enter faz login.
            const gate = document.getElementById('loginGate');
            if (gate && !gate.classList.contains('hidden')) {
                e.preventDefault();
                gateEntrar();
                return;
            }

            // 1) Modal aberto: Enter salva o que está sendo criado/editado.
            const modal = modalAbertoNoTopo();
            if (modal) {
                e.preventDefault();
                if (modal.confirmar) modal.confirmar();
                else modal.cancelar();
                return;
            }

            // 2) Campos com ação própria já tratam o Enter no próprio onkeydown.
            if (alvo && (alvo.id === 'quickTaskInput' || alvo.id === 'newStepInput')) return;

            // 3) Painel de detalhes: Enter grava a edição e tira o foco do campo.
            if (alvo && alvo.id === 'detailTaskTitle') {
                e.preventDefault();
                flushPendingDrawerEdits();
                renderCurrentView();
                alvo.blur();
                showToast("Tarefa atualizada!");
                return;
            }
            if (alvo && (alvo.id === 'detailTaskDueDate' || alvo.id === 'detailTaskPriority' ||
                         alvo.id === 'detailTaskCategory' || alvo.id === 'detailTaskProject')) {
                e.preventDefault();
                updateTaskFromDrawer();
                alvo.blur();
                showToast("Tarefa atualizada!");
                return;
            }

            // 4) Vault: Enter no título confirma o nome da nota.
            if (alvo && alvo.id === 'noteTitleInput') {
                e.preventDefault();
                saveNoteTitleLive();
                alvo.blur();
                return;
            }
        });

        /* ==================================================================
           NUVEM: configuração, conta e sincronização
           ================================================================== */
        let cloudInfo = { configured: false, signedIn: false };

        function apiPronta() {
            return window.pywebview && window.pywebview.api &&
                   typeof window.pywebview.api.cloud_status === 'function';
        }

        async function atualizarStatusNuvem() {
            if (!apiPronta()) return;
            try {
                cloudInfo = await window.pywebview.api.cloud_status();
                pintarBadgeNuvem();
                pintarModalNuvem();
                renderProfile();
            } catch (e) { console.warn('cloud_status:', e); }
        }

        /* A barra do topo mostra o estado do banco NA NUVEM.
           O caminho do arquivo local não aparece mais: o banco de referência
           passou a ser o Firebase, e o disco virou apenas cache. */
        function pintarBadgeNuvem() {
            const ic = document.getElementById('cloudBadgeIcon');
            const alvo = document.getElementById('db-filepath-text');
            const ponto = document.getElementById('status-dot-indicator');
            const barra = document.getElementById('dbStatusBar');
            if (!alvo) return;

            if (!cloudInfo.signedIn) {
                if (ic) ic.className = 'fa-solid fa-cloud-arrow-up text-[11px] text-amber-400';
                if (ponto) ponto.className = 'w-2 h-2 rounded-full bg-amber-500 shadow-sm';
                alvo.innerText = 'Sem conta';
                alvo.style.color = '#fbbf24';
                alvo.classList.remove('hidden');
                if (barra) barra.title = 'Clique para entrar na sua conta';
            } else {
                if (ic) ic.className = 'fa-solid fa-cloud text-[11px] text-emerald-400';
                if (ponto) ponto.className = 'w-2 h-2 rounded-full bg-emerald-500 shadow-sm';
                alvo.innerText = '';
                alvo.style.color = '';
                alvo.classList.add('hidden');
                if (barra) barra.title = `Conta: ${cloudInfo.email}`;
            }
        }

        /* Relata o que aconteceu com a nuvem, no mesmo padrão do Cogni:
           "Enviado às ...", "Atualizado às ...", "Offline (salvo local)". */
        function marcarEventoNuvem(evento) {
            const lbl = document.getElementById('status-save-label');
            const dot = document.getElementById('status-dot-indicator');
            if (!lbl) return;

            const t = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
            lbl.style.color = '';

            if (evento === 'offline') {
                lbl.innerText = 'Offline (salvo local)';
                lbl.style.color = '#fbbf24';
                if (dot) dot.className = 'w-2 h-2 rounded-full bg-amber-500 shadow-sm';
                return;
            }
            if (dot) dot.className = 'w-2 h-2 rounded-full bg-emerald-500 shadow-sm';
            const barraPop = document.getElementById('dbStatusBar');
            if (barraPop && (evento === 'enviado' || evento === 'atualizado')) {
                barraPop.classList.remove('nx-cloud-pop'); void barraPop.offsetWidth; barraPop.classList.add('nx-cloud-pop');
            }

            if (evento === 'enviado')       lbl.innerText = `Enviado às ${t}`;
            else if (evento === 'atualizado') lbl.innerText = `Atualizado às ${t}`;
            else                              lbl.innerText = 'Sincronizado';
        }

        function pintarModalNuvem() {
            const box = document.getElementById('cloudStatusBox');
            if (!box) return;

            if (!cloudInfo.configured) {
                box.innerHTML = '<span class="text-amber-300"><i class="fa-solid fa-triangle-exclamation mr-1"></i> Nenhum projeto conectado.</span> Preencha os campos abaixo para começar.';
            } else if (!cloudInfo.signedIn) {
                box.innerHTML = '<span class="text-amber-300"><i class="fa-solid fa-user-slash mr-1"></i> Nenhuma conta conectada.</span>';
            } else {
                box.innerHTML = `<span class="text-emerald-300"><i class="fa-solid fa-circle-check mr-1"></i> Conectado como <b>${escapeHtml(cloudInfo.email || '')}</b></span>
                    ${cloudInfo.lastSync ? `<br><span class="text-[10px] text-gray-500">Última sincronização: ${escapeHtml(cloudInfo.lastSync)}</span>` : ''}`;
            }

            const login = document.getElementById('cloudLoginForm');
            const logado = document.getElementById('cloudLoggedBox');
            if (login && logado) {
                login.classList.toggle('hidden', !!cloudInfo.signedIn);
                logado.classList.toggle('hidden', !cloudInfo.signedIn);
            }
            const sync = document.getElementById('cloudSyncSection');
            if (sync) sync.style.display = cloudInfo.signedIn ? '' : 'none';
        }

        function openCloudModal() {
            document.getElementById('cloudModal').classList.remove('hidden');
            document.getElementById('cloudModal').classList.add('flex');
            atualizarStatusNuvem();
        }
        function closeCloudModal() {
            document.getElementById('cloudModal').classList.add('hidden');
            document.getElementById('cloudModal').classList.remove('flex');
        }

        function _credenciais() {
            const email = document.getElementById('cloudEmail').value.trim();
            const senha = document.getElementById('cloudPassword').value;
            if (!email || !senha) { showToast('Informe e-mail e senha.'); return null; }
            return { email, senha };
        }

        async function entrarNaNuvem() {
            const c = _credenciais(); if (!c) return;
            const r = await window.pywebview.api.cloud_sign_in(c.email, c.senha);
            await _depoisDoLogin(r);
        }

        async function criarContaNaNuvem() {
            const c = _credenciais(); if (!c) return;
            const r = await window.pywebview.api.cloud_sign_up(c.email, c.senha);
            await _depoisDoLogin(r);
        }

        async function _depoisDoLogin(r) {
            if (r.status !== 'success') { showToast(r.message || 'Falha na autenticação.'); return; }
            document.getElementById('cloudPassword').value = '';
            showToast('Conectado! Sincronizando...');
            avisarMigracao(r);
            await atualizarStatusNuvem();
            // Recarrega passando pela reconciliação nuvem/local.
            isLoadedFromDisk = false; isInitializing = false;
            await initNativeApp();
            closeCloudModal();
        }

        async function sairDaNuvem() {
            if (!confirm('Sair da conta? Seus dados continuam salvos nesta máquina.')) return;

            // ORDEM IMPORTA: primeiro travar a gravacao e descartar qualquer
            // gravacao pendente. Sem isso, o timer de autosave poderia disparar
            // depois do logout e escrever os dados desta conta na pasta da
            // proxima que entrar.
            isLoadedFromDisk = false;
            dbBlocked = true;
            if (typeof saveStateTimeout !== 'undefined' && saveStateTimeout) {
                clearTimeout(saveStateTimeout);
                saveStateTimeout = null;
            }
            limparEstadoEmMemoria();

            await window.pywebview.api.cloud_sign_out();
            await atualizarStatusNuvem();
            closeCloudModal();
            closeProfileModal();
            modoLocalEscolhido = false;
            mostrarGate();
        }

        /* Zera tudo que ficou da conta anterior: estado, selecoes, avatar e
           o que esta desenhado na tela. */
        function limparEstadoEmMemoria() {
            state = { categories: [], projects: [], tasks: [], notepad: [], userProfile: {} };
            hideTaskDetailDrawer();
            selectedNoteId = null;
            avatarDataUri = null;
            try {
                selectedTaskIds.clear();
                selectedCategoryIds.clear();
                selectedProjectIds.clear();
                selectedNoteIds.clear();
            } catch (e) {}
            try {
                renderProfile();
                renderAll();
            } catch (e) {}
        }

        async function enviarParaNuvem() {
            if (!confirm('Enviar os dados desta máquina para a nuvem?\n\nO que estiver na nuvem será substituído.')) return;
            const r = await window.pywebview.api.cloud_push_now();
            showToast(r.status === 'success' ? 'Enviado para a nuvem.' : ('Falhou: ' + (r.message || '')));
            await atualizarStatusNuvem();
        }

        async function baixarDaNuvem() {
            if (!confirm('Baixar os dados da nuvem?\n\nO que estiver nesta máquina será substituído.')) return;
            const r = await window.pywebview.api.cloud_pull_now();
            if (r.status !== 'success') { showToast('Falhou: ' + (r.message || '')); return; }
            isLoadedFromDisk = false; isInitializing = false;
            await initNativeApp();
            marcarEventoNuvem('atualizado');
            showToast('Dados baixados da nuvem.');
            await atualizarStatusNuvem();
        }

        /* Conflito: nunca resolve sozinho — mostra os números e deixa escolher. */
        function avisarConflitoNuvem(info) {
            const local = info.localItems, nuvem = info.cloudItems;
            setTimeout(() => {
                alert(
                    "Os dados desta máquina e os da nuvem estão diferentes.\n\n" +
                    `Nesta máquina: ${local} item(ns)\n` +
                    `Na nuvem:      ${nuvem} item(ns)\n\n` +
                    "Como um dos lados tem menos conteúdo, nada foi sobrescrito " +
                    "automaticamente para não arriscar perder trabalho.\n\n" +
                    "Abra o painel da Nuvem e escolha 'Enviar' ou 'Baixar'."
                );
                openCloudModal();
            }, 400);
        }

        /* ---------------- Tela de entrada ---------------- */
        let modoLocalEscolhido = false;

        function mostrarGate() {
            const g = document.getElementById('loginGate');
            if (!g) return;
            g.classList.remove('hidden'); g.classList.add('flex');
            splashHide();
            setTimeout(() => { const e = document.getElementById('gateEmail'); if (e) e.focus(); }, 80);
        }
        function esconderGate() {
            const g = document.getElementById('loginGate');
            if (!g) return;
            g.classList.add('hidden'); g.classList.remove('flex');
        }
        function gateErro(msg) {
            const e = document.getElementById('gateError');
            if (!e) return;
            if (!msg) { e.classList.add('hidden'); return; }
            e.innerText = msg; e.classList.remove('hidden');
        }
        function gateOcupado(estado) {
            ['gateSignIn', 'gateSignUp'].forEach(id => {
                const b = document.getElementById(id);
                if (b) { b.disabled = estado; b.style.opacity = estado ? .55 : 1; }
            });
        }
        function gateCredenciais() {
            const email = (document.getElementById('gateEmail').value || '').trim();
            const senha = document.getElementById('gatePassword').value || '';
            if (!email || !senha) { gateErro('Informe e-mail e senha.'); return null; }
            return { email, senha };
        }

        async function gateEntrar()     { await gateAutenticar('cloud_sign_in'); }
        async function gateCriarConta() { await gateAutenticar('cloud_sign_up'); }

        async function gateAutenticar(metodo) {
            const c = gateCredenciais(); if (!c) return;
            gateErro(''); gateOcupado(true);
            try {
                const r = await window.pywebview.api[metodo](c.email, c.senha);
                if (r.status !== 'success') { gateErro(r.message || 'Falha na autenticação.'); return; }
                document.getElementById('gatePassword').value = '';
                esconderGate();
                // Descarta qualquer resquicio antes de carregar a conta nova.
                isLoadedFromDisk = false; isInitializing = false; dbBlocked = false;
                if (typeof saveStateTimeout !== 'undefined' && saveStateTimeout) {
                    clearTimeout(saveStateTimeout); saveStateTimeout = null;
                }
                limparEstadoEmMemoria();
                avisarMigracao(r);              // doNext -> NEXUS, se aplicavel
                await initNativeApp();          // carrega reconciliando com a nuvem
            } catch (e) {
                gateErro('Erro inesperado: ' + e);
            } finally {
                gateOcupado(false);
            }
        }

        function gateUsarLocal() {
            if (!confirm('Continuar sem conta?\n\nSeus dados ficarão apenas neste computador e não serão sincronizados.')) return;
            modoLocalEscolhido = true;
            esconderGate();
            isLoadedFromDisk = false; isInitializing = false;
            initNativeApp();
        }


        /* ================================================================
           ATUALIZACAO AUTOMATICA
           ================================================================
           O Python faz a checagem numa thread e guarda o resultado. O JS
           apenas consulta. Nada aqui bloqueia a interface: se o updater
           estiver indisponivel, o app funciona exatamente como antes.
        */
        let updInfo = null;
        let updPollTimer = null;

        function abrirUpdateModal() {
            const m = document.getElementById('updateModal');
            if (!m) return;
            m.classList.remove('hidden');
            m.classList.add('flex');
            mostrarDiagnosticoUpdate();
            if (updInfo) pintarUpdateModal(updInfo);
            else verificarAtualizacao(true);
        }

        function fecharUpdateModal() {
            const m = document.getElementById('updateModal');
            if (!m) return;
            m.classList.add('hidden');
            m.classList.remove('flex');
        }

        async function mostrarDiagnosticoUpdate() {
            const el = document.getElementById('updDiag');
            if (!el) return;
            try {
                const d = await window.pywebview.api.update_channel_info();
                let txt = 'canal: ' + d.channel
                    + (d.tlsVerificavel ? ' | TLS verificado' : ' | TLS SEM VERIFICACAO — atualizacao bloqueada');
                if (d.tlsDegradado) {
                    txt += ' | ATENCAO: alguma conexao de dados caiu para modo sem'
                         + ' verificacao de certificado (' + (d.tlsMotivo || '') + ')';
                }
                el.innerText = txt;
            } catch (e) { el.innerText = ''; }
        }

        /* Aviso persistente se a conexao de dados degradou. Login e atualizacao
           nunca degradam — recusam e falham. Mas os DADOS podem, para o app nao
           travar; nesse caso o usuario tem de ficar sabendo. */
        async function checarSegurancaDaConexao() {
            try {
                const st = await window.pywebview.api.security_status();
                if (!st) return;
                if (!st.tlsVerificavel) {
                    showToast('Este computador nao consegue validar certificados HTTPS. '
                        + 'Login e atualizacao ficam bloqueados por seguranca.');
                } else if (st.tlsDegradado) {
                    showToast('Aviso de seguranca: uma conexao de dados foi feita sem '
                        + 'verificar o certificado do servidor. Verifique se ha antivirus '
                        + 'ou proxy inspecionando HTTPS nesta rede.');
                }
            } catch (e) { /* diagnostico e opcional */ }
        }

        function pintarUpdateModal(info) {
            const box  = document.getElementById('updStatusBox');
            const btn  = document.getElementById('updBtnInstall');
            const nb   = document.getElementById('updNotesBox');
            const nt   = document.getElementById('updNotes');
            if (!box) return;

            if (!info) { box.innerHTML = '<span class="text-gray-500">Verificando...</span>'; return; }

            if (info.status === 'update_available') {
                box.innerHTML = '<span class="text-sky-300"><i class="fa-solid fa-circle-arrow-up mr-1"></i>'
                    + ' Versao <b>' + escapeHtml(info.latest) + '</b> disponivel</span>'
                    + '<br><span class="text-[10px] text-gray-500">Voce esta na ' + escapeHtml(info.current)
                    + (info.size ? ' &middot; download de ' + (info.size / 1048576).toFixed(1) + ' MB' : '')
                    + '</span>'
                    + (info.hasHash ? '' : '<br><span class="text-[10px] text-amber-400">Manifesto sem SHA-256: instalacao bloqueada por seguranca.</span>');
                if (btn) btn.classList.toggle('hidden', !info.hasHash);
                if (info.notes && nb && nt) { nt.innerText = info.notes; nb.classList.remove('hidden'); }
            } else if (info.status === 'up_to_date') {
                box.innerHTML = '<span class="text-emerald-300"><i class="fa-solid fa-circle-check mr-1"></i>'
                    + ' O NEXUS esta atualizado (' + escapeHtml(info.current) + ')</span>';
                if (btn) btn.classList.add('hidden');
                if (nb) nb.classList.add('hidden');
            } else {
                box.innerHTML = '<span class="text-amber-400"><i class="fa-solid fa-triangle-exclamation mr-1"></i> '
                    + escapeHtml(info.message || 'Nao foi possivel verificar.') + '</span>';
                if (btn) btn.classList.add('hidden');
            }
        }

        /* Aviso no canto superior direito: aparece ao abrir o app quando ha versao nova. */
        let updAvisoDispensado = '';
        let updToastTimer = null;
        function mostrarAvisoUpdate(info) {
            const el = document.getElementById('updToast');
            if (!el || !info || info.status !== 'update_available' || !info.hasHash) return;
            if (updAvisoDispensado === info.latest || (el.dataset.ver === info.latest && !el.classList.contains('hidden'))) return;
            el.dataset.ver = info.latest;
            document.getElementById('updToastVer').textContent = info.latest;
            document.getElementById('updToastSub').textContent = 'Você está na ' + info.current
                + (info.size ? ' · ' + (info.size / 1048576).toFixed(1) + ' MB' : '');
            const n = document.getElementById('updToastNotes');
            n.textContent = info.notes || 'Sem notas para esta versão.';
            n.classList.add('hidden');
            document.getElementById('updToastNotesBtn').style.display = '';
            document.getElementById('updToastProg').classList.add('hidden');
            document.getElementById('updToastActions').classList.remove('hidden');
            el.classList.remove('hidden');
        }
        function dispensarAvisoUpdate() {
            const el = document.getElementById('updToast');
            if (!el) return;
            updAvisoDispensado = el.dataset.ver || '';
            el.classList.add('hidden');
        }
        function alternarNotasDoAviso() {
            document.getElementById('updToastNotes').classList.toggle('hidden');
        }
        async function instalarDoAviso() {
            const btn = document.getElementById('updToastInstall');
            try {
                btn.disabled = true;
                document.getElementById('updToastProg').classList.remove('hidden');
                document.getElementById('updToastActions').classList.add('hidden');
                await window.pywebview.api.update_install();
                if (updToastTimer) clearInterval(updToastTimer);
                updToastTimer = setInterval(async () => {
                    try {
                        const p = await window.pywebview.api.update_progress();
                        if (!p) return;
                        document.getElementById('updToastBar').style.width = (p.pct || 0) + '%';
                        const ph = document.getElementById('updToastPhase');
                        ph.textContent = (UPD_FASES[p.fase] || p.fase || '') + (p.fase === 'downloading' ? ' ' + (p.pct || 0) + '%' : '');
                        if (p.fase === 'error') {
                            clearInterval(updToastTimer); updToastTimer = null;
                            ph.textContent = p.mensagem || 'Falha na atualização.';
                            btn.disabled = false;
                            document.getElementById('updToastActions').classList.remove('hidden');
                        }
                    } catch (e) { /* app fechando durante a instalacao: normal */ }
                }, 500);
            } catch (e) {
                btn.disabled = false;
                document.getElementById('updToastProg').classList.add('hidden');
                document.getElementById('updToastActions').classList.remove('hidden');
                showToast('Não foi possível iniciar a atualização.');
            }
        }

        function pintarBadgeUpdate(info) {
            const dot = document.getElementById('updateDot');
            const lbl = document.getElementById('updateDotLabel');
            if (!dot) return;
            if (info && info.status === 'update_available') {
                if (lbl) lbl.innerText = info.latest || 'novo';
                dot.classList.remove('hidden');
                dot.classList.add('flex');
            } else {
                dot.classList.add('hidden');
                dot.classList.remove('flex');
            }
        }

        async function verificarAtualizacao(manual) {
            const btn = document.getElementById('updBtnCheck');
            try {
                if (manual && btn) { btn.disabled = true; btn.classList.add('opacity-50'); }
                const r = manual
                    ? await window.pywebview.api.update_check_now()
                    : await window.pywebview.api.update_cached();
                if (r) { updInfo = r; pintarUpdateModal(r); pintarBadgeUpdate(r); if (!manual) mostrarAvisoUpdate(r); }
                if (manual && r && r.status === 'up_to_date') showToast('Nenhuma atualizacao disponivel.');
                return r;
            } catch (e) {
                if (manual) showToast('Falha ao verificar atualizacao.');
                return null;
            } finally {
                if (manual && btn) { btn.disabled = false; btn.classList.remove('opacity-50'); }
            }
        }

        async function instalarAtualizacao() {
            if (!confirm('Baixar e instalar a versao ' + ((updInfo && updInfo.latest) || 'nova') + '?\n\n'
                + 'O NEXUS vai fechar e reabrir sozinho ao final.\n'
                + 'Seus dados e sua conta permanecem intactos.')) return;
            const btn = document.getElementById('updBtnInstall');
            const box = document.getElementById('updProgressBox');
            try {
                if (btn) { btn.disabled = true; btn.classList.add('opacity-50'); }
                if (box) box.classList.remove('hidden');
                await window.pywebview.api.update_install();
                if (updPollTimer) clearInterval(updPollTimer);
                updPollTimer = setInterval(acompanharUpdate, 500);
            } catch (e) {
                showToast('Nao foi possivel iniciar a atualizacao.');
                if (btn) { btn.disabled = false; btn.classList.remove('opacity-50'); }
            }
        }

        const UPD_FASES = {
            idle: 'Aguardando', downloading: 'Baixando',
            verified: 'Integridade confirmada', installing: 'Instalando',
            error: 'Erro'
        };

        async function acompanharUpdate() {
            try {
                const p = await window.pywebview.api.update_progress();
                if (!p) return;
                const bar = document.getElementById('updBar');
                const ph  = document.getElementById('updPhase');
                const pc  = document.getElementById('updPct');
                if (bar) bar.style.width = (p.pct || 0) + '%';
                if (pc)  pc.innerText = (p.pct || 0) + '%';
                if (ph)  ph.innerText = UPD_FASES[p.fase] || p.fase || '-';

                if (p.fase === 'error') {
                    clearInterval(updPollTimer); updPollTimer = null;
                    const box = document.getElementById('updStatusBox');
                    if (box) box.innerHTML = '<span class="text-rose-400"><i class="fa-solid fa-circle-xmark mr-1"></i> '
                        + escapeHtml(p.mensagem || 'Falha na atualizacao.') + '</span>';
                    if (bar) bar.classList.replace('bg-[#4272c4]', 'bg-rose-500');
                    const btn = document.getElementById('updBtnInstall');
                    if (btn) { btn.disabled = false; btn.classList.remove('opacity-50'); }
                } else if (p.fase === 'installing') {
                    const box = document.getElementById('updStatusBox');
                    if (box) box.innerHTML = '<span class="text-sky-300"><i class="fa-solid fa-gear fa-spin mr-1"></i> '
                        + escapeHtml(p.mensagem || 'Instalando...') + '</span>';
                }
            } catch (e) { /* app fechando durante a instalacao: normal */ }
        }

        /* Aviso de migracao doNext -> NEXUS: aparece uma vez, so se algo foi
           efetivamente migrado. Silencio quando nao ha nada a dizer. */
        async function avisarMigracao(resLogin) {
            try {
                const disco = await window.pywebview.api.migration_report();
                if (disco && disco.arquivos > 0) {
                    showToast('Migracao concluida: ' + disco.arquivos
                        + ' arquivo(s) trazido(s) do doNext. A pasta antiga foi preservada.');
                }
            } catch (e) { /* cosmetico */ }
            const mg = resLogin && resLogin.migracao;
            if (mg && mg.status === 'migrated') {
                showToast('Dados da nuvem migrados do doNext para o NEXUS ('
                    + (mg.items || 0) + ' itens). O ramo antigo virou backup.');
            } else if (mg && mg.status === 'error' && mg.message) {
                showToast('Migracao da nuvem: ' + mg.message);
            }
        }

        /* ================================================================
           SANITIZACAO DO EDITOR DE NOTAS
           ================================================================
           O editor e um contenteditable: por natureza ele guarda HTML, e esse
           HTML volta para a tela via innerHTML. Isso e necessario para negrito,
           listas e links funcionarem.

           O problema: colar texto formatado de uma pagina web traz o HTML
           daquela pagina junto — inclusive <script>, onerror=, javascript: e
           <iframe>. Esse HTML fica GRAVADO na nota, sincroniza para a nuvem e
           roda de novo toda vez que a nota e aberta, em qualquer maquina.

           Num app pywebview isso e pior do que num site: o JavaScript da pagina
           tem acesso a window.pywebview.api, ou seja, a ponte para o Python.
           De "colei um texto" ate "abriram um arquivo na minha maquina" e um
           passo curto.

           A abordagem e lista de permissao: so passam as tags e atributos que o
           editor realmente usa. O resto e removido, mas o TEXTO e preservado —
           voce nao perde conteudo, so a formatacao exotica.
        */
        const TAGS_PERMITIDAS = new Set([
            'B','STRONG','I','EM','U','S','STRIKE','DEL','INS','MARK','SMALL',
            'SUB','SUP','BR','P','DIV','SPAN','H1','H2','H3','H4','H5','H6',
            'UL','OL','LI','BLOCKQUOTE','PRE','CODE','HR','A',
            'TABLE','THEAD','TBODY','TFOOT','TR','TD','TH','CAPTION','FONT'
        ]);
        const ATRIBUTOS_PERMITIDOS = new Set([
            'href','title','colspan','rowspan','align','color','face','start','type','data-nx-tasks',
            // 'style' entra, mas nunca cru: passa por sanitizarEstilo(). Sem
            // isso o Marca-texto (hiliteColor gera <span style="background-color">)
            // era apagado ao salvar e ao reabrir a nota.
            'style'
        ]);

        const CSS_PERMITIDO = new Set([
            'background-color', 'background', 'color',
            'font-weight', 'font-style', 'font-size', 'font-family',
            'text-decoration', 'text-decoration-line', 'text-align'
        ]);
        const CSS_VALOR_OK = new RegExp(
            '^(' +
              'rgba?\\([0-9,.%\\s]+\\)' +
              '|#[0-9a-fA-F]{3,8}' +
              '|[a-zA-Z]+' +
              '|[0-9.]+(px|pt|em|rem|%)' +
              '|[a-zA-Z0-9 ,\'"\\-]+' +
            ')$'
        );

        function sanitizarEstilo(valor) {
            const bruto = String(valor || '');
            const minusculo = bruto.toLowerCase();
            const proibido = ['url(', 'expression(', 'javascript:', '@import', '\\', '/*', '*/', '<'];
            for (const p of proibido) {
                if (minusculo.indexOf(p) !== -1) return '';
            }
            const saida = [];
            for (const decl of bruto.split(';')) {
                const i = decl.indexOf(':');
                if (i < 0) continue;
                const prop = decl.slice(0, i).trim().toLowerCase();
                const val = decl.slice(i + 1).trim();
                if (!prop || !val || !CSS_PERMITIDO.has(prop)) continue;
                if (val.length > 120 || !CSS_VALOR_OK.test(val)) continue;
                saida.push(prop + ': ' + val);
            }
            return saida.join('; ');
        }

        function _urlSegura(v) {
            /* Remove espacos e caracteres de controle antes de testar: o truque
               classico e "java\tscript:alert(1)", que passa numa checagem ingenua. */
            const limpo = String(v || '').replace(/[\u0000-\u0020]/g, '');
            return /^(https?:|mailto:|#|\/|\.)/i.test(limpo);
        }

        function sanitizarHtml(sujo) {
            /* <template> monta a arvore SEM executar nada: imagens nao sao
               baixadas, scripts nao rodam, onerror nao dispara. */
            const tpl = document.createElement('template');
            tpl.innerHTML = String(sujo == null ? '' : sujo);

            const remover = [];
            const caminhar = document.createTreeWalker(
                tpl.content, NodeFilter.SHOW_ELEMENT, null, false);

            let no;
            while ((no = caminhar.nextNode())) {
                const tag = no.tagName.toUpperCase();
                if (!TAGS_PERMITIDAS.has(tag)) { remover.push(no); continue; }

                /* Copia a lista antes de mexer: remover atributo durante a
                   iteracao faz o indice pular elementos. */
                for (const attr of Array.from(no.attributes)) {
                    const nome = attr.name.toLowerCase();

                    /* on* cobre onclick, onerror, onload, onmouseover e todo o
                       resto de uma vez. E o vetor mais comum de XSS colado. */
                    if (nome.startsWith('on') || !ATRIBUTOS_PERMITIDOS.has(nome)) {
                        no.removeAttribute(attr.name);
                        continue;
                    }
                    if (nome === 'href' && !_urlSegura(attr.value)) {
                        no.removeAttribute(attr.name);
                    }
                    if (nome === 'style') {
                        const limpo = sanitizarEstilo(attr.value);
                        if (limpo) no.setAttribute('style', limpo);
                        else no.removeAttribute('style');
                    }
                }

                if (tag === 'A' && no.getAttribute('href')) {
                    no.setAttribute('rel', 'noopener noreferrer');
                }

                /* Quadro de tarefas: so o marcador e salvo. O conteudo e montado
                   a partir de state.tasks ao abrir a nota (nunca fica defasado). */
                if (no.hasAttribute('data-nx-tasks')) {
                    if (tag === 'DIV') { no.setAttribute('data-nx-tasks', '1'); no.textContent = ''; }
                    else no.removeAttribute('data-nx-tasks');
                }
            }

            /* Remove a tag mas PRESERVA o texto de dentro. Excecao: script e
               style, onde o conteudo E o codigo. */
            for (const el of remover) {
                const pai = el.parentNode;
                if (!pai) continue;
                if (el.tagName === 'SCRIPT' || el.tagName === 'STYLE') {
                    pai.removeChild(el);
                } else {
                    while (el.firstChild) pai.insertBefore(el.firstChild, el);
                    pai.removeChild(el);
                }
            }
            return tpl.innerHTML;
        }

        /* Intercepta o colar e o arrastar: limpa ANTES de entrar no documento,
           para que o HTML sujo nunca chegue a ser gravado. */
        function instalarSanitizacaoDoEditor(ed) {
            if (!ed || ed.dataset.sanitizado === '1') return;
            ed.dataset.sanitizado = '1';

            // Links: URL digitada/colada vira link; clique abre no navegador.
            ed.addEventListener('input', function (e) {
                if (e.inputType === 'insertText' && e.data && /\s/.test(e.data)) linkificarNoCursor(ed);
                else if (e.inputType === 'insertParagraph') {
                    const sel = window.getSelection();
                    if (linkificarArvore(ed, sel && sel.anchorNode)) onPaneInput(Number(ed.dataset.pane));
                }
            });
            ed.addEventListener('click', function (e) {
                const a = e.target.closest && e.target.closest('a[href]');
                if (!a || !ed.contains(a)) return;
                e.preventDefault();
                const hr = a.getAttribute('href') || '';
                if (hr.startsWith('#nx-note:')) { nxAbrirPaginaCitada(hr.slice(9)); return; }
                if (hr.startsWith('#nx-task:')) { openTaskPeek(hr.slice(9)); return; }
                const api = window.pywebview && window.pywebview.api;
                if (api && api.open_external_target) {
                    api.open_external_target(a.href).then(r => { if (r && r.status === 'error') showToast(r.message || 'Não foi possível abrir o link.'); });
                }
            });

            ed.addEventListener('paste', function (e) {
                e.preventDefault();
                const dt = e.clipboardData || window.clipboardData;
                if (!dt) return;
                const html = dt.getData('text/html');
                const texto = dt.getData('text/plain');
                if (html) {
                    document.execCommand('insertHTML', false, sanitizarHtml(html));
                } else {
                    document.execCommand('insertText', false, texto || '');
                }
                setTimeout(() => { if (linkificarArvore(ed, null)) onPaneInput(Number(ed.dataset.pane)); }, 0);
            });

            ed.addEventListener('drop', function (e) {
                const dt = e.dataTransfer;
                if (!dt) return;
                const html = dt.getData('text/html');
                if (html) {
                    e.preventDefault();
                    document.execCommand('insertHTML', false, sanitizarHtml(html));
                }
            });
        }

        // Barra unica: o header faz o papel da barra de titulo do Windows.
        (function () {
            const ICO_MAX = '<svg width="10" height="10" viewBox="0 0 10 10"><rect x=".5" y=".5" width="9" height="9" fill="none" stroke="currentColor"/></svg>';
            const ICO_RES = '<svg width="10" height="10" viewBox="0 0 10 10"><path d="M2.5 2.5v-2h7v7h-2M.5 2.5h7v7h-7z" fill="none" stroke="currentColor"/></svg>';
            const api = () => window.pywebview && window.pywebview.api;
            function setMax(m) {
                document.querySelectorAll('.nx-rz').forEach(z => { z.style.display = m ? 'none' : 'block'; });
                const b = document.getElementById('nx-wc-max');
                if (b) { b.innerHTML = m ? ICO_RES : ICO_MAX; b.title = m ? 'Restaurar' : 'Maximizar'; }
            }
            window.nxWin = async function (fn) {
                try { const r = await api()[fn](); if (fn === 'win_toggle_maximize') setMax(r); } catch (e) {}
            };
            window.addEventListener('pywebviewready', async function () {
                try {
                    // 'shown' do pywebview pode chegar depois do ready: tenta por ~3s.
                    let ok = false;
                    for (let i = 0; i < 15 && !ok; i++) {
                        ok = await api().win_chrome();
                        if (!ok) await new Promise(r => setTimeout(r, 200));
                    }
                    if (!ok) return;
                    document.getElementById('nx-winctl').classList.replace('hidden', 'flex');
                    let busy = false;
                    function arrastar(e, edge) {
                        if (e.button !== 0) return;
                        e.preventDefault();
                        api().win_drag_begin(edge);
                        const mv = () => { if (busy) return; busy = true; api().win_drag_step().finally(() => { busy = false; }); };
                        const up = () => {
                            window.removeEventListener('mousemove', mv, true);
                            window.removeEventListener('mouseup', up, true);
                            api().win_drag_end();
                        };
                        window.addEventListener('mousemove', mv, true);
                        window.addEventListener('mouseup', up, true);
                    }
                    document.getElementById('nx-titlebar').addEventListener('mousedown', function (e) {
                        if (e.target.closest('button,a,input,select,textarea')) return;
                        if (e.detail === 2) { nxWin('win_toggle_maximize'); return; }
                        arrastar(e, '');
                    });
                    // Alcas de redimensionamento (bordas e cantos).
                    const T = 5, C = 10;
                    [['n', 'top:0;left:' + C + 'px;right:' + C + 'px;height:' + T + 'px;cursor:ns-resize'],
                     ['s', 'bottom:0;left:' + C + 'px;right:' + C + 'px;height:' + T + 'px;cursor:ns-resize'],
                     ['w', 'left:0;top:' + C + 'px;bottom:' + C + 'px;width:' + T + 'px;cursor:ew-resize'],
                     ['e', 'right:0;top:' + C + 'px;bottom:' + C + 'px;width:' + T + 'px;cursor:ew-resize'],
                     ['nw', 'top:0;left:0;width:' + C + 'px;height:' + C + 'px;cursor:nwse-resize'],
                     ['ne', 'top:0;right:0;width:' + C + 'px;height:' + C + 'px;cursor:nesw-resize'],
                     ['sw', 'bottom:0;left:0;width:' + C + 'px;height:' + C + 'px;cursor:nesw-resize'],
                     ['se', 'bottom:0;right:0;width:' + C + 'px;height:' + C + 'px;cursor:nwse-resize']
                    ].forEach(([edge, css]) => {
                        const d = document.createElement('div');
                        d.className = 'nx-rz';
                        d.style.cssText = 'position:fixed;z-index:2147483647;' + css;
                        d.addEventListener('mousedown', e => arrastar(e, edge));
                        document.body.appendChild(d);
                    });
                    const sync = async () => setMax(await api().win_is_maximized());
                    window.addEventListener('resize', sync);
                    sync();
                } catch (e) {}
            });
        })();

        function escapeHtml(str) { return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }
        function escapeJsStr(str) { return String(str).replace(/\\/g, '\\\\').replace(/'/g, "\\'"); }
    </script>
</body>
</html>
"""

def main():
    try:
        # ANTES de criar a janela: sem isso o Windows trata o processo como
        # "python.exe" e recusa o AUMID do NEXUS nas notificacoes.
        _registrar_identidade_windows()

        api = NexusDesktopAPI()
        window = webview.create_window(
            title='NEXUS',
            url=_escrever_ui_local('index.html', HTML_CONTENT.replace('__APP_VERSION__', APP_VERSION)),
            js_api=api,
            width=1320,
            height=850,
            min_size=(960, 640),
            resizable=True
        )
        api.set_window(window)
        # Janelinha da captura rapida: criada oculta, aparece no Ctrl+Alt+N.
        try:
            import ctypes
            sw, sh = ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1)
            api._qc_win = webview.create_window(
                'NEXUS - Captura rapida', url=_escrever_ui_local('captura.html', QC_HTML),
                js_api=api, width=620, height=118, x=max(0, (sw - 620) // 2), y=int(sh * 0.2),
                frameless=True, on_top=True, hidden=True, resizable=False, background_color='#0f0f0f')
            window.events.closed += (lambda: api._qc_win and api._qc_win.destroy())
            _iniciar_atalho_global(api)
        except Exception as e:
            print(f"[NEXUS] Captura rapida desativada: {e}")
        window.events.shown += (lambda: _instalar_chrome_unico(window))
        # Garantia de saida: um processo fantasma prende o perfil do WebView2 e
        # quebra a proxima abertura.
        window.events.closed += (lambda: threading.Thread(
            target=lambda: (time.sleep(5), os._exit(0)), daemon=True).start())
        # Perfil PERSISTENTE (padrao do pywebview e "privado"): sem isso as
        # preferencias da interface (localStorage) somem a cada abertura.
        perfil = os.path.join(os.path.dirname(api._base_dir), "webview")
        try:
            os.makedirs(perfil, exist_ok=True)
        except Exception:
            perfil = None
        # NEXUS_DEBUG=1 liga o DevTools (botao direito > Inspecionar) em todas as janelas.
        webview.start(debug=(os.environ.get("NEXUS_DEBUG") == "1"), private_mode=False, storage_path=perfil)
    except Exception as e:
        show_native_error_dialog("Erro ao Iniciar o NEXUS", f"Ocorreu um erro ao carregar o aplicativo:\n\n{traceback.format_exc()}")

if __name__ == '__main__':
    main()
