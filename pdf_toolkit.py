#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF Toolkit - công cụ PDF "all-in-one" (giao diện Tkinter)

Chức năng:
  1. Gộp nhiều file PDF (sắp xếp thứ tự)
  2. Cắt / tách / xoá trang (theo khoảng trang, mỗi N trang)
  3. Sửa chữ (tìm & thay thế, giữ cỡ chữ + màu gốc, hỗ trợ tiếng Việt)
  4. Đổi màu văn bản (tìm đoạn chữ -> đổi màu)
  5. Thêm chữ (click lên trang xem trước để chọn vị trí)
  6. Thêm hình ảnh (click để chọn vị trí)
  7. Đọc văn bản bằng giọng AI (edge-tts, có giọng tiếng Việt), lưu MP3

Cài đặt:
  pip install pymupdf edge-tts pygame
  (pygame chỉ để phát âm thanh ngay trong app; không có thì app mở bằng trình phát mặc định)

Chạy:
  python pdf_toolkit.py [file.pdf]
"""
import asyncio
import os
import re
import subprocess
import sys
import tempfile
import threading

import fitz  # PyMuPDF

try:
    import tkinter as tk
    from tkinter import colorchooser, filedialog, messagebox, ttk
except ImportError:  # cho phép import phần lõi khi không có Tk
    tk = None

# --------------------------------------------------------------------------- #
#  PHẦN LÕI (không phụ thuộc giao diện)
# --------------------------------------------------------------------------- #
FONT_CANDIDATES = [
    "C:/Windows/Fonts/arial.ttf",
    "C:/Windows/Fonts/times.ttf",
    "C:/Windows/Fonts/tahoma.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/Library/Fonts/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]

VOICES = [
    "vi-VN-HoaiMyNeural",
    "vi-VN-NamMinhNeural",
    "en-US-AriaNeural",
    "en-US-GuyNeural",
    "ja-JP-NanamiNeural",
    "ko-KR-SunHiNeural",
    "zh-CN-XiaoxiaoNeural",
]


def find_font():
    for p in FONT_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def hex_to_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def int_to_rgb(c):
    return ((c >> 16) & 255) / 255, ((c >> 8) & 255) / 255, (c & 255) / 255


def parse_pages(spec, n):
    """'1-3,5,8-' -> [0,1,2,4,7,...]  (đánh số từ 1). Rỗng/'all' = tất cả."""
    spec = (spec or "").strip().lower()
    if spec in ("", "all", "tat ca", "tất cả"):
        return list(range(n))
    out = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a = int(a) if a else 1
            b = int(b) if b else n
        else:
            a = b = int(part)
        if a < 1 or b > n or a > b:
            raise ValueError(f"Khoảng trang không hợp lệ: '{part}' (file có {n} trang)")
        out.extend(range(a - 1, b))
    seen, res = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            res.append(p)
    return res


def save_doc(doc, path):
    doc.save(path, garbage=3, deflate=True)


def merge_pdfs(paths, out):
    merged = fitz.open()
    for p in paths:
        with fitz.open(p) as d:
            merged.insert_pdf(d)
    save_doc(merged, out)
    merged.close()


def extract_pages(doc, pages, out):
    new = fitz.open()
    for p in pages:
        new.insert_pdf(doc, from_page=p, to_page=p)
    save_doc(new, out)
    new.close()


def split_every(doc, n, outdir, base="trang"):
    os.makedirs(outdir, exist_ok=True)
    files = []
    for start in range(0, len(doc), n):
        end = min(start + n, len(doc)) - 1
        new = fitz.open()
        new.insert_pdf(doc, from_page=start, to_page=end)
        f = os.path.join(outdir, f"{base}_{start + 1}-{end + 1}.pdf")
        save_doc(new, f)
        new.close()
        files.append(f)
    return files


def delete_pages(doc, pages):
    for p in sorted(set(pages), reverse=True):
        doc.delete_page(p)


def _sample_bg(page, r):
    """Lấy màu nền ngay bên trái vùng chữ để che chữ cũ cho liền màu."""
    try:
        x = max(r.x0 - 2.5, 0)
        clip = fitz.Rect(x, r.y0 + 1, x + 1.5, r.y0 + 2.5) & page.rect
        pix = page.get_pixmap(clip=clip, dpi=72)
        px = pix.pixel(0, 0)
        return tuple(c / 255 for c in px[:3])
    except Exception:
        return (1, 1, 1)


def replace_text(doc, old, new=None, color=None, pages=None, fontfile=None):
    """
    Tìm `old` (không phân biệt hoa/thường) và thay bằng `new`.
    new=None -> giữ nguyên chữ, chỉ đổi màu. color: RGB 0..1 hoặc None (giữ màu gốc).
    Làm theo từng dòng: xoá dòng cũ rồi viết lại, phần chữ phía sau tự dịch sang
    nên không bị chồng chữ khi chữ mới dài/ngắn hơn. Trả về số lần thay.
    """
    if not old:
        raise ValueError("Chưa nhập chữ cần tìm")
    new = old if new is None else new
    fontfile = fontfile or find_font()
    font = fitz.Font(fontfile=fontfile) if fontfile else fitz.Font("helv")
    pat = re.compile(re.escape(old), re.IGNORECASE)
    pages = range(len(doc)) if pages is None else pages
    count = 0
    for pno in pages:
        page = doc[pno]
        jobs = []
        for b in page.get_text("dict")["blocks"]:
            for ln in b.get("lines", []):
                if abs(ln["dir"][1]) > 0.01:  # bỏ qua chữ xoay
                    continue
                chars = []  # (ký tự, cỡ, màu int, baseline y)
                for s in ln["spans"]:
                    for ch in s["text"]:
                        chars.append((ch, s["size"], s["color"], s["origin"][1]))
                text = "".join(c[0] for c in chars)
                matches = list(pat.finditer(text))
                if not matches:
                    continue
                # dựng các "run" cùng kiểu: (text, size, rgb, baseline)
                runs, pos = [], 0

                def push(t, size, rgb, y):
                    if runs and runs[-1][1:] == (size, rgb, y):
                        runs[-1] = (runs[-1][0] + t, size, rgb, y)
                    else:
                        runs.append((t, size, rgb, y))

                for m in matches:
                    for i in range(pos, m.start()):
                        ch, sz, col, y = chars[i]
                        push(ch, sz, int_to_rgb(col), y)
                    ch, sz, col, y = chars[m.start()]
                    push(new, sz, color if color else int_to_rgb(col), y)
                    pos = m.end()
                    count += 1
                for i in range(pos, len(chars)):
                    ch, sz, col, y = chars[i]
                    push(ch, sz, int_to_rgb(col), y)
                r = fitz.Rect(ln["bbox"])
                jobs.append((r, ln["spans"][0]["origin"][0], runs, _sample_bg(page, r)))
        if not jobs:
            continue
        for r, _, _, bg in jobs:
            page.add_redact_annot(r, fill=bg)
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)
        for r, x, runs, _ in jobs:
            for t, size, rgb, y in runs:
                if not t:
                    continue
                kw = dict(fontsize=size, color=rgb)
                if fontfile:
                    kw.update(fontname="vnfont", fontfile=fontfile)
                else:
                    kw.update(fontname="helv")
                page.insert_text((x, y), t, **kw)
                x += font.text_length(t, fontsize=size)
    return count


def add_text(doc, pno, x, y, text, size=14, color=(0, 0, 0), fontfile=None):
    fontfile = fontfile or find_font()
    kw = dict(fontsize=size, color=color)
    if fontfile:
        kw.update(fontname="vnfont", fontfile=fontfile)
    else:
        kw.update(fontname="helv")
    doc[pno].insert_text((x, y + size), text, **kw)  # (x,y) = góc trên-trái của khối chữ


def add_image(doc, pno, x, y, width, image_path, height=None):
    with fitz.open(image_path) as im:  # lấy tỉ lệ ảnh
        r = im[0].rect
    height = height or width * r.height / r.width
    doc[pno].insert_image(fitz.Rect(x, y, x + width, y + height), filename=image_path)


def get_text(doc, pages):
    return "\n".join(doc[p].get_text("text") for p in pages).strip()


def tts_save(text, out_mp3, voice="vi-VN-HoaiMyNeural", rate_pct=0):
    import edge_tts  # pip install edge-tts

    async def _run():
        await edge_tts.Communicate(text, voice, rate=f"{rate_pct:+d}%").save(out_mp3)

    asyncio.run(_run())


# --------------------------------------------------------------------------- #
#  GIAO DIỆN
# --------------------------------------------------------------------------- #
class App:
    MAX_UNDO = 15

    def __init__(self, root):
        self.root = root
        root.title("PDF Toolkit")
        root.geometry("1280x800")
        self.doc = None
        self.path = None
        self.page = 0
        self.zoom = 1.0
        self.undo = []
        self.tk_img = None
        self.pick = None  # toạ độ click (điểm PDF)
        self.color_add = "#000000"
        self.color_rep = "#ff0000"
        self.player_proc = None
        self.mp3_tmp = None
        self.status = tk.StringVar(value="Mở một file PDF để bắt đầu (Ctrl+O)")
        self._build()
        root.bind("<Control-o>", lambda e: self.open_file())
        root.bind("<Control-s>", lambda e: self.save_as())
        root.bind("<Control-z>", lambda e: self.do_undo())

    # ---------- dựng giao diện ----------
    def _build(self):
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=6, pady=4)
        for txt, cmd in [("Mở…", self.open_file), ("Lưu thành…", self.save_as),
                         ("Hoàn tác", self.do_undo)]:
            ttk.Button(top, text=txt, command=cmd).pack(side="left", padx=2)
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=6)
        ttk.Button(top, text="◀", width=3, command=lambda: self.goto(self.page - 1)).pack(side="left")
        self.page_var = tk.StringVar(value="1")
        e = ttk.Entry(top, textvariable=self.page_var, width=5, justify="center")
        e.pack(side="left", padx=2)
        e.bind("<Return>", lambda ev: self.goto(int(self.page_var.get() or 1) - 1))
        self.page_total = ttk.Label(top, text="/ 0")
        self.page_total.pack(side="left")
        ttk.Button(top, text="▶", width=3, command=lambda: self.goto(self.page + 1)).pack(side="left", padx=2)
        ttk.Button(top, text="−", width=3, command=lambda: self.set_zoom(self.zoom / 1.2)).pack(side="left", padx=(10, 0))
        ttk.Button(top, text="+", width=3, command=lambda: self.set_zoom(self.zoom * 1.2)).pack(side="left")

        main = ttk.PanedWindow(self.root, orient="horizontal")
        main.pack(fill="both", expand=True, padx=6)

        # Xem trước
        left = ttk.Frame(main)
        self.canvas = tk.Canvas(left, bg="#808080", highlightthickness=0)
        vs = ttk.Scrollbar(left, orient="vertical", command=self.canvas.yview)
        hs = ttk.Scrollbar(left, orient="horizontal", command=self.canvas.xview)
        self.canvas.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        vs.pack(side="right", fill="y")
        hs.pack(side="bottom", fill="x")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Button-1>", self.on_click)
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(-1 * (e.delta // 120), "units"))
        main.add(left, weight=3)

        # Tab chức năng
        nb = ttk.Notebook(main)
        main.add(nb, weight=2)
        self._tab_merge(nb)
        self._tab_split(nb)
        self._tab_replace(nb)
        self._tab_addtext(nb)
        self._tab_image(nb)
        self._tab_tts(nb)

        ttk.Label(self.root, textvariable=self.status, relief="sunken", anchor="w").pack(fill="x", side="bottom")

    def _row(self, parent, label, widget_factory, r):
        ttk.Label(parent, text=label).grid(row=r, column=0, sticky="w", padx=4, pady=3)
        w = widget_factory(parent)
        w.grid(row=r, column=1, sticky="ew", padx=4, pady=3)
        return w

    # --- Tab 1: Gộp
    def _tab_merge(self, nb):
        f = ttk.Frame(nb)
        nb.add(f, text="Gộp file")
        self.merge_list = tk.Listbox(f, height=14, selectmode="extended")
        self.merge_list.pack(fill="both", expand=True, padx=6, pady=6)
        b = ttk.Frame(f)
        b.pack(fill="x", padx=6)
        for t, c in [("Thêm…", self.merge_add), ("Xoá", self.merge_del),
                     ("Lên ▲", lambda: self.merge_move(-1)), ("Xuống ▼", lambda: self.merge_move(1))]:
            ttk.Button(b, text=t, command=c).pack(side="left", padx=2)
        ttk.Button(f, text="GỘP → lưu file mới", command=self.do_merge).pack(fill="x", padx=6, pady=8)

    def merge_add(self):
        for p in filedialog.askopenfilenames(filetypes=[("PDF", "*.pdf")]):
            self.merge_list.insert("end", p)

    def merge_del(self):
        for i in reversed(self.merge_list.curselection()):
            self.merge_list.delete(i)

    def merge_move(self, d):
        sel = self.merge_list.curselection()
        if len(sel) != 1:
            return
        i = sel[0]
        j = i + d
        if 0 <= j < self.merge_list.size():
            v = self.merge_list.get(i)
            self.merge_list.delete(i)
            self.merge_list.insert(j, v)
            self.merge_list.selection_set(j)

    def do_merge(self):
        paths = list(self.merge_list.get(0, "end"))
        if len(paths) < 2:
            return messagebox.showwarning("Gộp", "Cần ít nhất 2 file")
        out = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")])
        if not out:
            return
        self.guard(lambda: (merge_pdfs(paths, out), self.load(out), self.say(f"Đã gộp {len(paths)} file → {out}")))

    # --- Tab 2: Cắt / tách
    def _tab_split(self, nb):
        f = ttk.Frame(nb)
        nb.add(f, text="Cắt / Tách")
        f.columnconfigure(1, weight=1)
        self.range_var = tk.StringVar()
        self._row(f, "Trang (vd 1-3,5,8-):", lambda p: ttk.Entry(p, textvariable=self.range_var), 0)
        ttk.Button(f, text="Trích các trang này → file mới", command=self.do_extract).grid(row=1, column=0, columnspan=2, sticky="ew", padx=6, pady=4)
        ttk.Button(f, text="Xoá các trang này khỏi file đang mở", command=self.do_delete).grid(row=2, column=0, columnspan=2, sticky="ew", padx=6, pady=4)
        ttk.Separator(f).grid(row=3, column=0, columnspan=2, sticky="ew", pady=8)
        self.n_var = tk.IntVar(value=1)
        self._row(f, "Tách mỗi N trang:", lambda p: ttk.Spinbox(p, from_=1, to=9999, textvariable=self.n_var), 4)
        ttk.Button(f, text="Tách thành nhiều file → chọn thư mục", command=self.do_split).grid(row=5, column=0, columnspan=2, sticky="ew", padx=6, pady=4)
        ttk.Button(f, text="Xoay trang hiện tại 90°", command=self.do_rotate).grid(row=6, column=0, columnspan=2, sticky="ew", padx=6, pady=4)

    def do_extract(self):
        if not self.need_doc():
            return
        pages = parse_pages(self.range_var.get(), len(self.doc))
        out = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")])
        if out:
            self.guard(lambda: (extract_pages(self.doc, pages, out), self.say(f"Đã trích {len(pages)} trang → {out}")))

    def do_delete(self):
        if not self.need_doc():
            return
        def run():
            pages = parse_pages(self.range_var.get(), len(self.doc))
            if len(pages) >= len(self.doc):
                raise ValueError("Không thể xoá hết tất cả các trang")
            self.push_undo()
            delete_pages(self.doc, pages)
            self.page = min(self.page, len(self.doc) - 1)
            self.render()
            self.say(f"Đã xoá {len(pages)} trang")
        self.guard(run)

    def do_split(self):
        if not self.need_doc():
            return
        d = filedialog.askdirectory()
        if d:
            base = os.path.splitext(os.path.basename(self.path or "tai_lieu"))[0]
            self.guard(lambda: self.say(f"Đã tách thành {len(split_every(self.doc, self.n_var.get(), d, base))} file trong {d}"))

    def do_rotate(self):
        if not self.need_doc():
            return
        self.push_undo()
        p = self.doc[self.page]
        p.set_rotation((p.rotation + 90) % 360)
        self.render()

    # --- Tab 3: Sửa chữ / đổi màu
    def _tab_replace(self, nb):
        f = ttk.Frame(nb)
        nb.add(f, text="Sửa chữ / Đổi màu")
        f.columnconfigure(1, weight=1)
        self.find_var, self.repl_var, self.rpages_var = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self._row(f, "Tìm chữ:", lambda p: ttk.Entry(p, textvariable=self.find_var), 0)
        self._row(f, "Thay bằng:", lambda p: ttk.Entry(p, textvariable=self.repl_var), 1)
        self._row(f, "Trang (trống = tất cả):", lambda p: ttk.Entry(p, textvariable=self.rpages_var), 2)
        self.recolor = tk.BooleanVar(value=False)
        cf = ttk.Frame(f)
        cf.grid(row=3, column=0, columnspan=2, sticky="w", padx=4, pady=3)
        ttk.Checkbutton(cf, text="Đổi màu chữ", variable=self.recolor).pack(side="left")
        self.rep_color_btn = tk.Button(cf, text="  màu  ", bg=self.color_rep, command=self.pick_rep_color)
        self.rep_color_btn.pack(side="left", padx=6)
        ttk.Label(f, text="• Để trống ô 'Thay bằng' + tick 'Đổi màu' = chỉ đổi màu đoạn chữ tìm được.\n"
                          "• Giữ nguyên cỡ chữ; font thay thế mặc định Arial (hỗ trợ tiếng Việt).",
                  foreground="#555", justify="left").grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=6)
        ttk.Button(f, text="THỰC HIỆN", command=self.do_replace).grid(row=5, column=0, columnspan=2, sticky="ew", padx=6, pady=8)

    def pick_rep_color(self):
        c = colorchooser.askcolor(color=self.color_rep)[1]
        if c:
            self.color_rep = c
            self.rep_color_btn.config(bg=c)

    def do_replace(self):
        if not self.need_doc():
            return
        def run():
            old, new = self.find_var.get(), self.repl_var.get()
            pages = parse_pages(self.rpages_var.get(), len(self.doc))
            color = hex_to_rgb(self.color_rep) if self.recolor.get() else None
            if new == "" and color is None:
                raise ValueError("Nhập chữ thay thế, hoặc tick 'Đổi màu chữ'")
            self.push_undo()
            n = replace_text(self.doc, old, new if new != "" else None, color, pages)
            self.render()
            self.say(f"Đã xử lý {n} vị trí" if n else "Không tìm thấy chữ cần tìm (PDF scan ảnh thì không sửa được chữ)")
        self.guard(run)

    # --- Tab 4: Thêm chữ
    def _tab_addtext(self, nb):
        f = ttk.Frame(nb)
        nb.add(f, text="Thêm chữ")
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Nội dung:").grid(row=0, column=0, sticky="nw", padx=4, pady=3)
        self.at_text = tk.Text(f, height=5, width=30)
        self.at_text.grid(row=0, column=1, sticky="ew", padx=4, pady=3)
        self.at_size = tk.DoubleVar(value=14)
        self._row(f, "Cỡ chữ:", lambda p: ttk.Spinbox(p, from_=4, to=200, textvariable=self.at_size), 1)
        self.at_x, self.at_y = tk.DoubleVar(value=50), tk.DoubleVar(value=50)
        self._row(f, "X (điểm):", lambda p: ttk.Entry(p, textvariable=self.at_x), 2)
        self._row(f, "Y (điểm):", lambda p: ttk.Entry(p, textvariable=self.at_y), 3)
        cf = ttk.Frame(f)
        cf.grid(row=4, column=0, columnspan=2, sticky="w", padx=4, pady=3)
        ttk.Label(cf, text="Màu:").pack(side="left")
        self.at_color_btn = tk.Button(cf, text="  màu  ", bg=self.color_add, fg="white", command=self.pick_add_color)
        self.at_color_btn.pack(side="left", padx=6)
        ttk.Label(f, text="Mẹo: click lên trang bên trái để chọn vị trí.", foreground="#555").grid(row=5, column=0, columnspan=2, sticky="w", padx=6)
        ttk.Button(f, text="THÊM CHỮ vào trang hiện tại", command=self.do_addtext).grid(row=6, column=0, columnspan=2, sticky="ew", padx=6, pady=8)

    def pick_add_color(self):
        c = colorchooser.askcolor(color=self.color_add)[1]
        if c:
            self.color_add = c
            self.at_color_btn.config(bg=c)

    def do_addtext(self):
        if not self.need_doc():
            return
        def run():
            txt = self.at_text.get("1.0", "end").rstrip("\n")
            if not txt:
                raise ValueError("Chưa nhập nội dung")
            self.push_undo()
            add_text(self.doc, self.page, self.at_x.get(), self.at_y.get(), txt,
                     self.at_size.get(), hex_to_rgb(self.color_add))
            self.render()
            self.say("Đã thêm chữ")
        self.guard(run)

    # --- Tab 5: Ảnh
    def _tab_image(self, nb):
        f = ttk.Frame(nb)
        nb.add(f, text="Thêm ảnh")
        f.columnconfigure(1, weight=1)
        self.img_path = tk.StringVar()
        row = ttk.Frame(f)
        ttk.Entry(row, textvariable=self.img_path).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="…", width=3, command=lambda: self.img_path.set(
            filedialog.askopenfilename(filetypes=[("Ảnh", "*.png *.jpg *.jpeg *.bmp *.gif *.webp")]) or self.img_path.get())).pack(side="left")
        ttk.Label(f, text="File ảnh:").grid(row=0, column=0, sticky="w", padx=4, pady=3)
        row.grid(row=0, column=1, sticky="ew", padx=4)
        self.im_x, self.im_y, self.im_w = tk.DoubleVar(value=50), tk.DoubleVar(value=50), tk.DoubleVar(value=150)
        self._row(f, "X (điểm):", lambda p: ttk.Entry(p, textvariable=self.im_x), 1)
        self._row(f, "Y (điểm):", lambda p: ttk.Entry(p, textvariable=self.im_y), 2)
        self._row(f, "Rộng (điểm):", lambda p: ttk.Entry(p, textvariable=self.im_w), 3)
        ttk.Label(f, text="Chiều cao tự theo tỉ lệ ảnh. Click lên trang để chọn góc trên-trái.", foreground="#555").grid(row=4, column=0, columnspan=2, sticky="w", padx=6)
        ttk.Button(f, text="CHÈN ẢNH vào trang hiện tại", command=self.do_image).grid(row=5, column=0, columnspan=2, sticky="ew", padx=6, pady=8)

    def do_image(self):
        if not self.need_doc():
            return
        def run():
            if not os.path.exists(self.img_path.get()):
                raise ValueError("Chưa chọn file ảnh hợp lệ")
            self.push_undo()
            add_image(self.doc, self.page, self.im_x.get(), self.im_y.get(), self.im_w.get(), self.img_path.get())
            self.render()
            self.say("Đã chèn ảnh")
        self.guard(run)

    # --- Tab 6: Đọc bằng giọng AI
    def _tab_tts(self, nb):
        f = ttk.Frame(nb)
        nb.add(f, text="Đọc bằng AI")
        f.columnconfigure(1, weight=1)
        self.voice = tk.StringVar(value=VOICES[0])
        self._row(f, "Giọng đọc:", lambda p: ttk.Combobox(p, textvariable=self.voice, values=VOICES), 0)
        self.rate = tk.IntVar(value=0)
        self._row(f, "Tốc độ (%, −50…+50):", lambda p: ttk.Scale(p, from_=-50, to=50, variable=self.rate), 1)
        self.tpages = tk.StringVar()
        self._row(f, "Trang (trống = trang hiện tại):", lambda p: ttk.Entry(p, textvariable=self.tpages), 2)
        b = ttk.Frame(f)
        b.grid(row=3, column=0, columnspan=2, sticky="ew", padx=6, pady=8)
        ttk.Button(b, text="▶ Đọc", command=self.do_speak).pack(side="left", padx=2)
        ttk.Button(b, text="■ Dừng", command=self.stop_speak).pack(side="left", padx=2)
        ttk.Button(b, text="Lưu MP3…", command=self.do_save_mp3).pack(side="left", padx=2)
        ttk.Label(f, text="Dùng Microsoft Edge TTS → cần Internet. Văn bản lấy từ lớp chữ của PDF\n(PDF scan ảnh cần OCR trước).", foreground="#555", justify="left").grid(row=4, column=0, columnspan=2, sticky="w", padx=6)

    def _tts_text(self):
        pages = parse_pages(self.tpages.get(), len(self.doc)) if self.tpages.get().strip() else [self.page]
        txt = get_text(self.doc, pages)
        if not txt:
            raise ValueError("Không có chữ để đọc (có thể là PDF scan ảnh)")
        return txt

    def do_speak(self):
        if not self.need_doc():
            return
        try:
            txt = self._tts_text()
        except Exception as e:
            return messagebox.showerror("Lỗi", str(e))
        self.stop_speak()
        voice, rate = self.voice.get(), int(self.rate.get())
        self.say("Đang tạo giọng đọc…")

        def work():
            try:
                out = os.path.join(tempfile.gettempdir(), "pdf_toolkit_tts.mp3")
                tts_save(txt, out, voice, rate)
                self.root.after(0, lambda: self.play(out))
            except Exception as e:
                self.root.after(0, lambda: messagebox.showerror("TTS", f"{e}\n\nCài: pip install edge-tts (và cần Internet)"))
        threading.Thread(target=work, daemon=True).start()

    def play(self, mp3):
        self.say("Đang đọc…")
        try:
            import pygame
            pygame.mixer.init()
            pygame.mixer.music.load(mp3)
            pygame.mixer.music.play()
            return
        except Exception:
            pass
        if sys.platform.startswith("win"):
            os.startfile(mp3)
        elif sys.platform == "darwin":
            self.player_proc = subprocess.Popen(["afplay", mp3])
        else:
            self.player_proc = subprocess.Popen(["xdg-open", mp3])

    def stop_speak(self):
        try:
            import pygame
            if pygame.mixer.get_init():
                pygame.mixer.music.stop()
        except Exception:
            pass
        if self.player_proc and self.player_proc.poll() is None:
            self.player_proc.terminate()

    def do_save_mp3(self):
        if not self.need_doc():
            return
        try:
            txt = self._tts_text()
        except Exception as e:
            return messagebox.showerror("Lỗi", str(e))
        out = filedialog.asksaveasfilename(defaultextension=".mp3", filetypes=[("MP3", "*.mp3")])
        if not out:
            return
        voice, rate = self.voice.get(), int(self.rate.get())
        self.say("Đang tạo MP3…")

        def work():
            try:
                tts_save(txt, out, voice, rate)
                self.root.after(0, lambda: self.say(f"Đã lưu {out}"))
            except Exception as e:
                self.root.after(0, lambda: messagebox.showerror("TTS", str(e)))
        threading.Thread(target=work, daemon=True).start()

    # ---------- xử lý tài liệu / xem trước ----------
    def say(self, msg):
        self.status.set(msg)

    def guard(self, fn):
        try:
            fn()
        except Exception as e:
            messagebox.showerror("Lỗi", str(e))

    def need_doc(self):
        if self.doc is None:
            messagebox.showinfo("PDF Toolkit", "Hãy mở một file PDF trước (Ctrl+O)")
            return False
        return True

    def open_file(self):
        p = filedialog.askopenfilename(filetypes=[("PDF", "*.pdf")])
        if p:
            self.guard(lambda: self.load(p))

    def load(self, path):
        if self.doc:
            self.doc.close()
        self.doc = fitz.open(path)
        self.path, self.page, self.undo = path, 0, []
        self.render()
        self.say(f"Đã mở: {path}")

    def save_as(self):
        if not self.need_doc():
            return
        out = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF", "*.pdf")],
                                           initialfile=os.path.basename(self.path or "ket_qua.pdf"))
        if out:
            self.guard(lambda: (save_doc(self.doc, out), self.say(f"Đã lưu: {out}")))

    def push_undo(self):
        self.undo.append(self.doc.tobytes())
        self.undo = self.undo[-self.MAX_UNDO:]

    def do_undo(self):
        if not self.undo:
            return self.say("Không còn gì để hoàn tác")
        data = self.undo.pop()
        self.doc.close()
        self.doc = fitz.open("pdf", data)
        self.page = min(self.page, len(self.doc) - 1)
        self.render()
        self.say("Đã hoàn tác")

    def goto(self, n):
        if self.doc and 0 <= n < len(self.doc):
            self.page = n
            self.render()

    def set_zoom(self, z):
        self.zoom = max(0.3, min(4.0, z))
        if self.doc:
            self.render()

    def render(self):
        if not self.doc:
            return
        pix = self.doc[self.page].get_pixmap(matrix=fitz.Matrix(self.zoom * 1.3, self.zoom * 1.3))
        self.scale = self.zoom * 1.3
        self.tk_img = tk.PhotoImage(data=pix.tobytes("png"))
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self.tk_img, anchor="nw")
        self.canvas.config(scrollregion=(0, 0, pix.width, pix.height))
        self.page_var.set(str(self.page + 1))
        self.page_total.config(text=f"/ {len(self.doc)}")
        if self.pick:
            self.draw_marker()

    def on_click(self, ev):
        if not self.doc:
            return
        cx, cy = self.canvas.canvasx(ev.x), self.canvas.canvasy(ev.y)
        x, y = round(cx / self.scale, 1), round(cy / self.scale, 1)
        self.pick = (x, y)
        for v in (self.at_x, self.im_x):
            v.set(x)
        for v in (self.at_y, self.im_y):
            v.set(y)
        self.render()
        self.say(f"Đã chọn vị trí X={x}, Y={y} (điểm PDF)")

    def draw_marker(self):
        x, y = self.pick[0] * self.scale, self.pick[1] * self.scale
        self.canvas.create_line(x - 8, y, x + 8, y, fill="red", width=2)
        self.canvas.create_line(x, y - 8, x, y + 8, fill="red", width=2)


def main():
    if tk is None:
        sys.exit("Thiếu Tkinter. Windows/macOS cài Python bản chuẩn; Linux: sudo apt install python3-tk")
    root = tk.Tk()
    app = App(root)
    if len(sys.argv) > 1 and os.path.exists(sys.argv[1]):
        app.load(sys.argv[1])
    root.mainloop()


if __name__ == "__main__":
    main()
