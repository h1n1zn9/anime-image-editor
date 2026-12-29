"""Studio desktop. Only the Tk thread reads or updates widgets."""
import ctypes
import json
import os
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .config import EditorConfig, IMAGE_EXTS
from .file_ops import (RenameOp, apply_rename_plan, batch_rename_pic_files,
                       export_filelist, list_pic_files, undo_last_rename)
from .runtime import WarmWorkerClient, terminate_process_tree
from .text_utils import make_s2t_converter, sanitize_filename_stem


def category(status):
    if status.startswith(("失敗","錯誤","更名失敗","failed")):
        return "失敗"
    if status in ("略過","skipped","未變更"):
        return "略過"
    return "待檢查" if status == "待檢查" else "OK"


def preview_ops(rows):
    return [RenameOp(r["fname"], r["new_fname"]) for r in rows
            if r.get("new_fname") and r["new_fname"] != r["fname"]]


def accept_drops(root, callback):
    from ctypes import wintypes as w
    user, shell = ctypes.windll.user32, ctypes.windll.shell32
    root.update_idletasks()
    user.GetAncestor.argtypes = [w.HWND, w.UINT]
    user.GetAncestor.restype = w.HWND
    shell.DragAcceptFiles.argtypes = [w.HWND, w.BOOL]
    shell.DragAcceptFiles.restype = None
    shell.DragQueryFileW.argtypes = [w.HANDLE, w.UINT, w.LPWSTR, w.UINT]
    shell.DragQueryFileW.restype = w.UINT
    shell.DragFinish.argtypes = [w.HANDLE]
    shell.DragFinish.restype = None
    hwnd = w.HWND(user.GetAncestor(w.HWND(root.winfo_id()), 2))
    proc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t,w.HWND,w.UINT,w.WPARAM,w.LPARAM)
    setter = user.SetWindowLongPtrW
    setter.restype = ctypes.c_void_p
    setter.argtypes = [w.HWND,ctypes.c_int,ctypes.c_void_p]
    user.CallWindowProcW.restype = ctypes.c_ssize_t
    user.CallWindowProcW.argtypes = [ctypes.c_void_p,w.HWND,w.UINT,w.WPARAM,w.LPARAM]

    @proc
    def handle(h,msg,wp,lp):
        if msg == 0x233:
            drop = w.HANDLE(wp)
            try:
                buf = ctypes.create_unicode_buffer(32768)
                if shell.DragQueryFileW(drop,0,buf,len(buf)):
                    root.after_idle(callback,buf.value)
            finally:
                shell.DragFinish(drop)
            return 0
        return user.CallWindowProcW(previous,h,msg,wp,lp)

    previous = setter(hwnd,-4,handle)
    if not previous:
        raise ctypes.WinError()
    shell.DragAcceptFiles(hwnd,True)
    root.drop_handler = handle
    root.restore_proc = lambda: setter(hwnd,-4,previous)


class Studio:
    def __init__(self, root, base):
        import tkinter as tk
        from tkinter import ttk
        from tkinter.scrolledtext import ScrolledText
        self.root, self.base = root, Path(base)
        self.path = self.base/"config.json"
        self.cfg = EditorConfig.load(self.path)
        self.folder = self.base/"pic"
        self.worker = WarmWorkerClient(self.base, self.cfg.python_override or None, ("numpy","PIL"))
        self.pool = ThreadPoolExecutor(2)
        self.ui_queue = queue.Queue()
        self.rows, self.buttons = [], []
        self.is_busy = self.closing = self.preview = False
        self.token = self.hits = 0
        self.restore = None
        root.title("動畫圖編輯器   /   Studio  2.0")
        root.geometry("1120x720")
        root.minsize(920,600)
        bg, card, fg, mint = "#161922","#1f2430","#edf2fa","#10b981"
        root.configure(bg=bg)
        style = ttk.Style(root)
        style.theme_use("clam")
        root.option_add("*Font","{Microsoft JhengHei UI} 10")
        style.configure(".",background=bg,foreground=fg,fieldbackground=card,
                        bordercolor=bg,lightcolor=bg,darkcolor=bg,troughcolor=card)
        style.configure("TButton",background="#30394b",padding=6)
        style.configure("Accent.TButton",background=mint,foreground="#082019")
        style.configure("Stop.TButton",background="#ad303f")
        style.configure("Treeview",background=card,rowheight=30)
        style.configure("Treeview.Heading",background="#30394b",padding=5)
        style.configure("Horizontal.TProgressbar",background=mint)
        style.configure("TNotebook.Tab",padding=(14,7))
        for name in ("TButton","Accent.TButton","Stop.TButton","TCheckbutton",
                     "TRadiobutton","Treeview.Heading","TNotebook.Tab"):
            style.map(name,background=[("disabled","#242936"),("active","#40536a"),
                                       ("selected","#235849")],foreground=[("disabled","#8592a9")])
        style.map("TCombobox",fieldbackground=[("readonly",card)],foreground=[("readonly",fg)])
        style.map("Treeview",background=[("selected","#24566a")])
        root.option_add("*TCombobox*Listbox.foreground", "#111827")
        root.option_add("*TCombobox*Listbox.background", "#ffffff")

        def bar(parent,side="top"):
            f = ttk.Frame(parent)
            f.pack(side=side,fill="x",pady=4)
            return f

        def button(parent,label,command,side="left",style="TButton",lock=True):
            b = ttk.Button(parent,text=label,command=command,style=style)
            b.pack(side=side,fill="x",padx=2,pady=3)
            if lock:
                self.buttons.append(b)
            return b

        wrap = ttk.Frame(root,padding=14)
        wrap.pack(fill="both",expand=True)
        top = bar(wrap)
        ttk.Label(top,text="STUDIO  /  02",foreground=mint,font=("Segoe UI",13,"bold")).pack(side="left",padx=6)
        button(top,"選擇資料夾",self.choose)
        button(top,"開啟資料夾",lambda:self.open_path(self.folder),lock=False)
        button(top,"釋放顯存",lambda:self.launch("unload"),"right")
        self.state = ttk.Label(top,foreground="#8be6cd")
        self.state.pack(side="right",padx=8)
        self.count = ttk.Label(top,foreground=mint)
        self.count.pack(side="right")
        self.location = tk.StringVar()
        ttk.Entry(top,textvariable=self.location,state="readonly").pack(fill="x",expand=True,padx=8)
        right = ttk.Frame(wrap,width=320)
        right.pack(side="right",fill="y",padx=(14,0))
        right.pack_propagate(False)
        self.stop_button = button(right,"⏹  停止執行    Esc",self.stop,"bottom","Stop.TButton",False)
        button(right,"開啟 OCR 紀錄  ·  ocr_log.csv",lambda:self.open_path(self.base/"ocr_log.csv"),"bottom",lock=False)
        tabs = ttk.Notebook(right)
        tabs.pack(fill="both",expand=True)
        actions, settings = ttk.Frame(tabs,padding=6),ttk.Frame(tabs,padding=6)
        tabs.add(actions,text="工作台")
        tabs.add(settings,text="速度與精度")
        for label,key in [("🔍  預覽 OCR 辨識  (Dry-Run)","preview"),
                          ("⚡  執行 OCR 辨識改檔名","ocr"),
                          ("寫入檔案註解  ·  JPG + 無損 PNG","comment"),
                          ("匯出檔名清單","export")]:
            button(actions,label,lambda k=key:self.launch(k),"top",
                   "Accent.TButton" if key=="preview" else "TButton")
        self.recursive = tk.BooleanVar()
        ttk.Checkbutton(actions,text="含子目錄",variable=self.recursive).pack(anchor="w")
        ttk.Separator(actions).pack(fill="x",pady=7)
        for label,key in [("檔名簡轉繁  ·  簡 → 繁","s2t"),("檔名修字","fix"),
                          ("偵測重複／相似截圖  ·  dHash","dedup"),("一鍵還原上次更名    Ctrl+Z","undo")]:
            button(actions,label,lambda k=key:self.launch(k),"top")
            if key=="fix":
                self.rules_label = ttk.Label(actions,foreground="#a3b6cf")
                self.rules_label.pack()
        self.vars = {}
        self.engine = tk.StringVar(value=self.cfg.engine)
        ttk.Label(settings,text="OCR 引擎").pack(anchor="w")
        combo = ttk.Combobox(settings,textvariable=self.engine,state="readonly",
                             values=("auto","easyocr","winocr","rapidocr"))
        combo.pack(fill="x",pady=8)
        combo.bind("<<ComboboxSelected>>",self.save)
        self.ratio = tk.DoubleVar(value=self.cfg.subtitle_ratio)
        self.percent = ttk.Label(settings)
        self.percent.pack(anchor="w")
        ttk.Scale(settings,from_=.15,to=1,variable=self.ratio,command=self.save).pack(fill="x",pady=8)
        for key,label in [("adaptive_scale","智慧縮放加速"),("contrast_boost","淡字對比強化"),
                          ("bilingual_cjk_only","雙語僅留中文"),("auto_s2t","辨識後自動簡轉繁"),
                          ("use_cache","啟用內容快取")]:
            self.vars[key] = tk.BooleanVar(value=getattr(self.cfg,key))
            ttk.Checkbutton(settings,text=label,variable=self.vars[key],command=self.save).pack(anchor="w",pady=5)
        button(settings,"編輯自訂錯字規則",self.edit_rules,"top",lock=False)

        left = ttk.Frame(wrap)
        left.pack(fill="both",expand=True)
        tools = bar(left)
        self.filter = tk.StringVar(value="全部")
        for name in ("全部","待檢查","OK","略過","失敗"):
            ttk.Radiobutton(tools,text=name,value=name,variable=self.filter,command=self.filter_rows).pack(side="left")
        self.query = tk.StringVar()
        self.query.trace_add("write",self.filter_rows)
        ttk.Label(tools,text="搜尋").pack(side="left",padx=5)
        ttk.Entry(tools,textvariable=self.query,width=10).pack(side="left",fill="x",expand=True)
        foot = bar(left,"bottom")
        self.apply = button(foot,"套用預覽更名",lambda:self.launch("apply"),"right","Accent.TButton")
        self.progress = ttk.Label(foot,text="就緒   ·   可拖入圖片或資料夾")
        self.progress.pack(anchor="w")
        self.meter = ttk.Progressbar(foot)
        self.meter.pack(fill="x",pady=3)
        lower = bar(left,"bottom")
        self.thumb = tk.Label(lower,bg=card,fg=fg,text="點選列預覽圖片")
        self.thumb.pack(side="left",padx=(0,8))
        logs = ttk.Frame(lower)
        logs.pack(fill="both",expand=True)
        heads = bar(logs)
        self.logbox = ScrolledText(logs,height=5,width=16,bg=card,fg=fg,relief="flat",wrap="word")
        for tag,color in (("info","#a9d9eb"),("warn","#f59e0b"),("error","#ff7575")):
            self.logbox.tag_config(tag,foreground=color)
        button(heads,"執行日誌  ▾",self.toggle,lock=False)
        button(heads,"清除",lambda:self.logbox.delete("1.0","end"),"right",lock=False)
        self.logbox.pack(fill="both",expand=True)
        cols = ("原檔名","新檔名 / 預覽","OCR 原始文字","信心","狀態","耗時/快取")
        self.tree = ttk.Treeview(left,columns=cols,show="headings",selectmode="browse")
        for col,width in zip(cols,(130,145,145,60,80,80)):
            self.tree.heading(col,text=col)
            self.tree.column(col,width=width,minwidth=45)
        scroll = ttk.Scrollbar(left,command=self.tree.yview)
        scroll.pack(side="right",fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill="both",expand=True)
        self.tree.tag_configure("待檢查",foreground="#ffc664")
        self.tree.tag_configure("失敗",foreground="#ff7575")
        self.tree.bind("<<TreeviewSelect>>",self.show_image)
        self.tree.bind("<Double-1>",self.edit)
        for key,fn in [("<Control-o>",self.choose),("<Control-z>",lambda:self.launch("undo")),
                       ("<F5>",self.refresh),("<Escape>",self.stop)]:
            root.bind(key,lambda e,f=fn:f())
        if os.name=="nt":
            try:
                accept_drops(root,self.choose)
            except Exception as exc:
                self.log(exc,"warn")
        root.protocol("WM_DELETE_WINDOW",self.on_close)
        self.settings()
        self.ready()
        self.refresh()
        self.drain()

    def settings(self):
        self.percent.config(text=f"字幕區域   {self.cfg.subtitle_ratio:.0%}")
        self.rules_label.config(text="  ".join(f"{a}→{b}" for a,b in self.cfg.typo_rules.items())[:42])

    def save(self,*_):
        self.cfg.engine = self.engine.get()
        self.cfg.subtitle_ratio = round(self.ratio.get(),2)
        for k,v in self.vars.items():
            setattr(self.cfg,k,v.get())
        self.settings()
        if not self.is_busy:
            self.ready()
        if self.restore:
            self.root.after_cancel(self.restore)
        self.restore = self.root.after(250,self.persist)

    def persist(self):
        self.restore = None
        try:
            self.cfg.save(self.path)
        except OSError as exc:
            self.log(exc,"error")

    def edit_rules(self):
        import tkinter as tk
        from tkinter import ttk,messagebox
        dialog = tk.Toplevel(self.root)
        dialog.title("錯字規則 · 每行一組 原字=新字")
        area = tk.Text(dialog,width=42,height=14)
        area.pack()
        area.insert("1.0","\n".join(f"{a}={b}" for a,b in self.cfg.typo_rules.items()))

        def commit():
            lines = [x for x in area.get("1.0","end").splitlines() if x.strip()]
            if any("=" not in x or not x.split("=",1)[0].strip() for x in lines):
                return messagebox.showerror("格式錯誤","每行請輸入 原字=新字",parent=dialog)
            self.cfg.typo_rules = dict(x.split("=",1) for x in lines)
            self.save()
            dialog.destroy()
        ttk.Button(dialog,text="儲存",command=commit).pack(fill="x")
        dialog.grab_set()

    def log(self,msg,tag="info"):
        self.logbox.insert("end",str(msg)+"\n",tag)
        self.logbox.see("end")

    def toggle(self):
        if self.logbox.winfo_ismapped():
            self.logbox.pack_forget()
        else:
            self.logbox.pack(fill="both",expand=True)

    def open_path(self,path):
        try:
            os.startfile(path)
        except (OSError,AttributeError) as exc:
            self.log(exc,"error")

    def choose(self,path=None):
        from tkinter import filedialog
        if self.is_busy or self.closing:
            return
        path = path or filedialog.askdirectory()
        if path:
            p = Path(path)
            self.folder = p if p.is_dir() else p.parent
            self.clear()
            self.ready()
            self.refresh()

    def refresh(self):
        folder = self.folder
        self.location.set(str(folder))
        if not self.preview and not self.is_busy and all(r["status"]=="原圖" for r in self.rows):
            self.clear()
        def scan():
            try:
                names = list_pic_files(folder,IMAGE_EXTS)
                self.ui_queue.put(("count",(folder,names)))
            except Exception as exc:
                self.ui_queue.put(("error",str(exc)))
        self.pool.submit(scan)

    def clear(self):
        self.token += 1
        self.thumb.config(image="",text="點選列預覽圖片")
        for i in range(len(self.rows)):
            self.tree.delete(str(i))
        self.rows.clear()
        self.preview = False
        self.hits = 0

    def visible(self,row):
        return (self.filter.get() in ("全部",category(row["status"])) and
                self.query.get().casefold() in " ".join(map(str,row.values())).casefold())

    def filter_rows(self,*_):
        for i,row in enumerate(self.rows):
            if self.visible(row):
                self.tree.move(str(i),"","end")
            else:
                self.tree.detach(str(i))

    def insert(self,row):
        key = str(len(self.rows))
        self.rows.append(row)
        duration = "快取" if row.get("cached") else f"{row['elapsed_ms']:.0f} ms" if "elapsed_ms" in row else ""
        values = (row["fname"],row.get("new_fname",""),row.get("raw",""),
                  f"{row['conf']:.0%}" if "conf" in row else "",row["status"],duration)
        self.tree.insert("","end",iid=key,values=values,tags=(category(row["status"]),))
        if not self.visible(row):
            self.tree.detach(key)

    def show_image(self,*_):
        if not self.tree.selection():
            return
        row = self.rows[int(self.tree.selection()[0])]
        name = row["fname"] if self.preview else row.get("new_fname") or row["fname"]
        path,ratio = self.folder/name,self.cfg.subtitle_ratio
        self.token += 1
        token = self.token
        def load():
            try:
                from PIL import Image,ImageDraw
                with Image.open(path) as src:
                    src.thumbnail((215,136))
                    im = src.convert("RGB")
                w,h = im.size
                ImageDraw.Draw(im).rectangle((0,int(h*(1-ratio)),w-1,h-1),outline="#ff4141",width=2)
                self.ui_queue.put(("image",(token,im)))
            except Exception:
                self.ui_queue.put(("image",(token,f"{name[:23]}\n字幕區 {ratio:.0%}")))
        self.pool.submit(load)

    def edit(self,event):
        from tkinter import simpledialog
        key = self.tree.identify_row(event.y)
        if not key or self.is_busy or not self.preview:
            return
        row = self.rows[int(key)]
        val = simpledialog.askstring("預覽更名","新檔名（不含副檔名）",initialvalue=Path(row["new_fname"]).stem)
        if val and sanitize_filename_stem(val)==val:
            row["new_fname"] = val+Path(row["fname"]).suffix
            row["status"] = "手動"
            self.tree.set(key,1,row["new_fname"])
            self.tree.set(key,4,"手動")
            self.tree.item(key,tags=("OK",))
            self.filter_rows()
            self.ready()
        elif val:
            self.log("檔名包含非法字元或保留名稱","warn")

    def ready(self):
        for b in self.buttons:
            b.config(state="normal")
        self.stop_button.config(state="disabled")
        self.apply.config(state="normal" if self.preview and preview_ops(self.rows) else "disabled")
        self.state.config(text=f"引擎 {self.cfg.engine}   ·   Worker {'常駐' if self.worker.proc else '待命'}")

    def launch(self,key):
        if self.is_busy or self.closing:
            return
        import copy
        cfg,folder,recursive = copy.deepcopy(self.cfg),self.folder,self.recursive.get()
        plan = preview_ops(self.rows) if key=="apply" else []
        if key in ("preview","ocr","comment","fix","s2t","undo","dedup"):
            self.clear()
        self.preview = key=="preview" or self.preview
        self.is_busy = True
        self.hits = 0
        self.cancel_event = cancel = threading.Event()
        self.finished = done = threading.Event()
        self.remote = key in ("preview","ocr","comment","dedup","unload")
        for b in self.buttons:
            b.config(state="disabled")
        self.stop_button.config(state="normal")
        self.state.config(text=f"{cfg.engine}   ·   Worker 執行中")
        self.meter.config(value=0)
        self.progress.config(text="處理中…")
        self.meter.start(20)
        self.log(f"開始  ·  {key}")
        send = self.ui_queue.put
        history = self.base/"undo_history.json"

        def work():
            try:
                if folder == self.base/"pic":
                    folder.mkdir(exist_ok=True)
                if not folder.is_dir():
                    raise FileNotFoundError(folder)
                if cancel.is_set():
                    return
                if self.remote:
                    cmd = {"preview":"run_ocr","ocr":"run_ocr","comment":"run_comment"}.get(key,key)
                    result = self.worker.request(cmd,pic_dir=str(folder),config=cfg,dry_run=key=="preview",
                                                 event_cb=lambda r:send(("progress",r)))
                    if key=="dedup":
                        for kind,title in (("exact","完全重複"),("similar","相似")):
                            for i,group in enumerate(result[kind],1):
                                for name in group:
                                    send(("row",dict(fname=name,status=f"{title} {i}")))
                        send(("info",f"重複 {len(result['exact'])} 組，相似 {len(result['similar'])} 組"))
                    elif key=="comment":
                        send(("info","成功 {success}，略過 {skipped}，失敗 {failed}".format(**result)))
                    return
                if key=="export":
                    names = export_filelist(folder,self.base/"file_list.txt",recursive,cancel_event=cancel)
                    send(("info",f"file_list.txt  ·  {len(names)} 筆"))
                    return
                if key=="apply":
                    report = apply_rename_plan(folder,plan,history,"Studio")
                elif key=="undo":
                    report = undo_last_rename(self.base,folder)
                else:
                    def convert(text):
                        for old,new in cfg.typo_rules.items():
                            text = text.replace(old,new)
                        return text
                    if key=="s2t":
                        convert = make_s2t_converter()[0]
                        if not convert:
                            raise RuntimeError("無可用簡繁轉換器")
                    report = batch_rename_pic_files(folder,convert,history_path=history,label=key,cancel_event=cancel)
                if report.failed:
                    raise RuntimeError(str(report.failed))
                if key=="apply":
                    send(("clear",None))
                for op in report.ops:
                    send(("row",dict(fname=op.old_name,new_fname=op.new_name,status="OK")))
                send(("info",f"更名 {report.renamed} 筆，略過 {len(report.skipped)} 筆"))
            except Exception as exc:
                send(("error",str(exc)))
            finally:
                done.set()
                send(("done",cancel.is_set()))
        threading.Thread(target=work,daemon=True).start()

    def stop(self):
        if not self.is_busy or self.cancel_event.is_set():
            return
        self.stop_button.config(state="disabled")
        self.cancel_event.set()
        self.log("等待安全停止…","warn")
        done,remote = self.finished,self.remote
        def interrupt():
            try:
                if remote and not done.is_set():
                    proc = self.worker.proc
                    self.worker.cancel()
                    if not done.wait(12) and not done.is_set() and self.worker.proc:
                        proc = self.worker.proc
                        self.ui_queue.put(("warn","取消逾時，強制停止可能遺漏未落盤的還原紀錄"))
                        terminate_process_tree(proc)
            except Exception as exc:
                self.ui_queue.put(("error",str(exc)))
        threading.Thread(target=interrupt,daemon=True).start()

    def on_close(self):
        from tkinter import messagebox
        if self.closing:
            return
        if self.is_busy and not messagebox.askyesno("安全離開","正在執行作業，要停止並等待寫入完成嗎？"):
            return
        self.closing = True
        if self.is_busy:
            self.stop()
        else:
            self.shutdown()

    def shutdown(self):
        if self.restore:
            self.root.after_cancel(self.restore)
            self.persist()
        self.root.withdraw()
        def finish():
            try:
                self.pool.shutdown(cancel_futures=True)
                self.worker.shutdown()
            except Exception as exc:
                self.ui_queue.put(("error",str(exc)))
            finally:
                self.ui_queue.put(("exit",None))
        threading.Thread(target=finish,daemon=True).start()

    def drain(self):
        deadline = time.monotonic()+.012
        while time.monotonic()<deadline:
            try:
                kind,data = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                if kind=="exit":
                    if hasattr(self.root,"restore_proc"):
                        self.root.restore_proc()
                    self.root.destroy()
                    return
                if kind=="done":
                    self.meter.stop()
                    self.is_busy = False
                    self.progress.config(text="已停止" if data else "作業結束")
                    self.log("已取消" if data else "作業結束")
                    if self.closing:
                        self.shutdown()
                    else:
                        self.ready()
                        self.refresh()
                        if not self.rows:
                            self.progress.config(text="就緒")
                elif kind=="count":
                    folder,names = data
                    if folder==self.folder:
                        self.count.config(text=f"{len(names)} 張")
                        if not self.is_busy and not self.rows and not self.preview:
                            for name in names:
                                self.insert(dict(fname=name,status="原圖"))
                elif kind=="clear":
                    self.clear()
                elif kind=="image":
                    token,im = data
                    if token==self.token:
                        if isinstance(im,str):
                            self.thumb.config(image="",text=im)
                        else:
                            from PIL.ImageTk import PhotoImage
                            self.thumb.photo = PhotoImage(im)
                            self.thumb.config(image=self.thumb.photo,text="")
                elif kind=="row":
                    self.insert(data)
                elif kind=="progress":
                    if data["idx"]==1:
                        self.meter.stop()
                    self.insert(data)
                    self.hits += int(data.get("cached",False))
                    n,total = data["idx"],data["total"]
                    self.meter.config(maximum=total,value=n)
                    if "throughput_ips" in data:
                        self.progress.config(text=f"進度 {n}/{total}  |  {data['throughput_ips']:.1f} 張/秒  |  剩餘 {data.get('eta_sec',0):.0f}s  |  快取 {self.hits} 張")
                    else:
                        self.progress.config(text=f"進度 {n}/{total}  |  {data.get('fname', '')}")
                    if category(data["status"])=="失敗":
                        self.log(data["fname"]+" "+data.get("error",data["status"]),"error")
                else:
                    self.log(data,kind)
            except Exception as exc:
                self.log(exc,"error")
        self.root.after(20,self.drain)


def main():
    if os.name=="nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (OSError,AttributeError):
            pass
    import tkinter as tk
    root = tk.Tk()
    Studio(root,Path(sys.executable if getattr(sys,"frozen",False) else sys.argv[0]).resolve().parent)
    root.mainloop()
